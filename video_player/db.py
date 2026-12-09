import os

import psycopg
from psycopg.rows import dict_row


def connect():
    return psycopg.connect(
        os.environ.get(
            "DATABASE_URL", "postgresql://player:player@127.0.0.1:55432/video_player"
        ),
        row_factory=dict_row,
    )
