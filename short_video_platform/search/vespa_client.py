from io import BytesIO
from math import ceil
import os
from pathlib import Path
import re
from time import monotonic, sleep
from zipfile import ZipFile

import httpx


DEFAULT_URL = "http://127.0.0.1:58080"
DEFAULT_CONFIG_URL = "http://127.0.0.1:59071"
KINDS = ("video", "segment")
PACKAGE = Path(__file__).with_name("vespa")


class IndexUnavailable(RuntimeError):
    pass


def namespace():
    name = os.environ.get("SEARCH_NAMESPACE", "platform")
    if not re.fullmatch(r"[a-z][a-z0-9_-]{0,79}", name):
        raise ValueError("invalid SEARCH_NAMESPACE")
    return name


class Vespa:
    def __init__(self, timeout=2):
        self.url = os.environ.get("VESPA_URL", DEFAULT_URL).rstrip("/")
        self.http = httpx.Client(timeout=timeout, trust_env=False)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.http.close()

    def request(self, method, path, *, url=None, **kwargs):
        try:
            response = self.http.request(method, (url or self.url) + path, **kwargs)
            response.raise_for_status()
            return response.json()
        except (httpx.HTTPError, ValueError) as exc:
            detail = ""
            if isinstance(exc, httpx.HTTPStatusError):
                detail = ": " + exc.response.text[:1500]
            raise IndexUnavailable(f"Vespa {method} {path} failed{detail}") from exc

    def document(self, name, kind, key):
        return f"/document/v1/{name}/{kind}/docid/{key}"

    def put(self, name, kind, key, fields):
        self.request("POST", self.document(name, kind, key), json={"fields": fields})

    def check_generation(self, name, generation):
        self.request("GET", self.document(name, "video", generation + "-manifest"))

    def remove_inactive(self, name, generation):
        for kind in KINDS:
            selection = f'id.namespace == "{name}"'
            if generation:
                selection += f' AND {kind}.generation != "{generation}"'
            params = {"cluster": "content", "selection": selection}
            while True:
                removed = self.request("DELETE", self.document(name, kind, ""), params=params)
                if "continuation" not in removed:
                    break
                params["continuation"] = removed["continuation"]

    def search(self, generation, query_terms=(), *, limit=12, max_duration_ms=None, vector=None,
               offset=0, timeout=None):
        if not query_terms and vector is None:
            return []
        conditions = [
            "generation contains @generation", "!(search_id contains @manifest)",
        ]
        params = {
            "generation": generation, "manifest": "__manifest__", "hits": limit, "timeout": "0.8s",
        }
        if offset:
            params["offset"] = offset
        request_options = {}
        if timeout is not None:
            params["timeout"] = f"{ceil(timeout * 1000)}ms"
            request_options["timeout"] = timeout
        if vector is None:
            conditions.append("userInput(@terms)")
            params.update(terms=" ".join(query_terms), ranking="lexical", type="any")
        else:
            conditions.append(
                f"({{targetHits:{int(limit)},approximate:false}}nearestNeighbor(embedding,vector))"
            )
            params.update({"ranking": "semantic", "input.query(vector)": vector})
        if max_duration_ms is not None:
            conditions.append(f"duration_ms <= {int(max_duration_ms)}")
        params["yql"] = (
            "select * from sources video, segment where " + " and ".join(conditions)
            + " order by '[relevance]' desc, search_id asc"
        )
        root = self.request("POST", "/search/", json=params, **request_options).get("root", {})
        if root.get("errors") or not root.get("coverage", {}).get("full"):
            raise IndexUnavailable(f"incomplete Vespa results: {root.get('errors', root.get('coverage'))}")
        return [{"score": hit["relevance"], **hit["fields"]} for hit in root.get("children", [])]


def deploy():
    archive = BytesIO()
    with ZipFile(archive, "w") as zipped:
        for item in sorted(PACKAGE.rglob("*")):
            if item.is_file():
                zipped.write(item, item.relative_to(PACKAGE))
    config = os.environ.get("VESPA_CONFIG_URL", DEFAULT_CONFIG_URL).rstrip("/")
    with Vespa(timeout=60) as vespa:
        vespa.request("POST", "/application/v2/tenant/default/prepareandactivate",
                      url=config, content=archive.getvalue(), headers={"Content-Type": "application/zip"})
    deadline = monotonic() + 90
    with Vespa() as vespa:
        while True:
            try:
                vespa.request("GET", "/ApplicationStatus")
                vespa.search("deployment-readiness", ("h00",), limit=1)
                return
            except IndexUnavailable:
                if monotonic() >= deadline:
                    raise
                sleep(1)
