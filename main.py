import os

import httpx
import psycopg
from dotenv import load_dotenv
from fastapi import Depends, FastAPI, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from psycopg.rows import dict_row

import lessons
import progress

load_dotenv()  # reads the .env file in this folder

app = FastAPI(title="ISL Learning API")
bearer = HTTPBearer()  # adds the "Authorize" button on /docs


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


def current_user_id(token: HTTPAuthorizationCredentials = Depends(bearer)) -> str:
    """Ask Supabase Auth who owns this login token."""
    try:
        response = httpx.get(
            os.environ["SUPABASE_URL"].rstrip("/") + "/auth/v1/user",
            headers={
                "apikey": os.environ["SUPABASE_PUBLISHABLE_KEY"],
                "Authorization": f"Bearer {token.credentials}",
            },
            timeout=10,
        )
    except httpx.HTTPError:
        raise HTTPException(503, "Login service unavailable")
    if response.status_code != 200:
        print("Login check failed:", response.status_code)
        raise HTTPException(401, "Invalid or expired login")
    return response.json()["id"]


@app.get("/me")
def me(user_id: str = Depends(current_user_id)):
    with connect() as conn:
        cur = conn.cursor(row_factory=dict_row)
        lessons.refresh_hearts(cur, user_id)
        profile = cur.execute(
            """SELECT u.username, u.display_name, u.daily_goal_xp,
                      s.xp_total, s.pearls, s.hearts,
                      -- show 0 once more days were missed than freezes can cover
                      CASE WHEN (now() AT TIME ZONE u.timezone)::date - s.streak_last_date - 1
                                <= s.streak_freezes
                           THEN s.streak_current ELSE 0 END AS streak_current,
                      s.streak_longest, s.streak_freezes
               FROM users u JOIN user_stats s ON s.user_id = u.id
               WHERE u.id = %s""",
            (user_id,),
        ).fetchone()
    if profile is None:
        raise HTTPException(404, "Profile not found")
    return profile


@app.get("/course")
def course(user_id: str = Depends(current_user_id)):
    """Sections > units > levels, each level marked completed, unlocked or locked."""
    with connect() as conn:
        rows = conn.cursor(row_factory=dict_row).execute(
            """SELECT s.id AS section_id, s.title AS section_title,
                      u.id AS unit_id, u.title AS unit_title, u.kind AS unit_kind,
                      l.id AS level_id, l.level_number,
                      p.level_id IS NOT NULL AS completed
               FROM sections s
               JOIN units u ON u.section_id = s.id
               JOIN levels l ON l.unit_id = u.id
                            AND l.kind IN ('standard', 'personalized')  -- hides pool/bonus
               LEFT JOIN user_level_progress p
                      ON p.level_id = l.id AND p.user_id = %s
               ORDER BY s.display_order, u.display_order, l.level_number""",
            (user_id,),
        ).fetchall()

    sections, units = {}, {}
    previous_done = True  # so the very first level is unlocked
    for row in rows:
        section = sections.get(row["section_id"])
        if section is None:
            section = sections[row["section_id"]] = {
                "id": row["section_id"], "title": row["section_title"], "units": []}
        unit = units.get(row["unit_id"])
        if unit is None:
            unit = units[row["unit_id"]] = {
                "id": row["unit_id"], "title": row["unit_title"],
                "kind": row["unit_kind"], "levels": []}
            section["units"].append(unit)

        if row["completed"]:
            status = "completed"
        elif previous_done:
            status = "unlocked"
        else:
            status = "locked"
        previous_done = row["completed"]
        unit["levels"].append(
            {"id": row["level_id"], "number": row["level_number"], "status": status})

    return {"sections": list(sections.values())}


@app.post("/levels/{level_id}/start")
def start(level_id: int, user_id: str = Depends(current_user_id)):
    with connect() as conn:  # saved only if everything succeeds
        return lessons.start_level(conn.cursor(row_factory=dict_row), user_id, level_id)


@app.post("/attempts/{attempt_id}/answer")
def answer(attempt_id: int, body: progress.Answer, user_id: str = Depends(current_user_id)):
    with connect() as conn:
        return progress.submit_answer(conn.cursor(row_factory=dict_row), user_id, attempt_id, body)


@app.post("/attempts/{attempt_id}/finish")
def finish(attempt_id: int, user_id: str = Depends(current_user_id)):
    with connect() as conn:
        return progress.finish_level(conn.cursor(row_factory=dict_row), user_id, attempt_id)