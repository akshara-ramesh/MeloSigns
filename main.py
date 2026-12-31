import os

import psycopg
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException

load_dotenv()  # reads the .env file in this folder

app = FastAPI(title="ISL Learning API")


def connect():
    return psycopg.connect(
        os.environ["DATABASE_URL"],
        password=os.environ["DB_PASSWORD"],
        connect_timeout=10,
    )


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/health/db")
def health_db():
    try:
        with connect() as conn:
            words = conn.execute("SELECT count(*) FROM signs").fetchone()[0]
    except Exception as error:
        print("Database error:", error)
        raise HTTPException(503, "Database connection failed")
    return {"status": "ok", "words": words}
