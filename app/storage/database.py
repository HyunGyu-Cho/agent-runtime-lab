import os

import psycopg

from dotenv import load_dotenv


load_dotenv()


def get_connection():
    return psycopg.connect(
        host="127.0.0.1",
        port=os.getenv("POSTGRES_PORT"),
        dbname=os.getenv("POSTGRES_DB"),
        user=os.getenv("POSTGRES_USER"),
        password=os.getenv("POSTGRES_PASSWORD"),
        connect_timeout=5,
    )


if __name__ == "__main__":

    with get_connection() as conn:

        with conn.cursor() as cursor:

            cursor.execute("""
                SELECT current_database(), current_user, version()
            """)

            result = cursor.fetchone()

            print(result)