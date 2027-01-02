"""Answering questions and finishing a level."""
import re
from datetime import timedelta

from fastapi import HTTPException
from pydantic import BaseModel

import lessons


class Pair(BaseModel):
    video_sign_id: int
    word_sign_id: int


class Answer(BaseModel):
    question_id: int
    sign_id: int | None = None        # choose-a-word / choose-a-video questions
    text: str | None = None           # typing questions
    pairs: list[Pair] | None = None   # match pairs: every try the user made
    passed: bool | None = None        # webcam: the model's verdict


def key(text):
    return re.sub(r"[^a-z0-9]", "", text.lower())


def lock_attempt(cur, user_id, attempt_id):
    cur.execute("SELECT level_id, status FROM level_attempts WHERE id = %s AND user_id = %s FOR UPDATE",
                (attempt_id, user_id))
    attempt = cur.fetchone()
    if attempt is None:
        raise HTTPException(404, "Attempt not found")
    if attempt["status"] != "in_progress":
        raise HTTPException(409, f"This attempt is already {attempt['status']}")
    return attempt


def attempt_questions(cur, user_id, level_id):
    """The question ids that belong to this level for this user."""
    cur.execute(
        """SELECT id FROM questions WHERE level_id = %(level)s
           UNION
           SELECT question_id FROM personalized_level_questions
           WHERE level_id = %(level)s AND user_id = %(user)s""",
        {"level": level_id, "user": user_id})
    return {r["id"] for r in cur.fetchall()}


def check(cur, answer):
    """Return (is it correct, the right answer)."""
    cur.execute(
        """SELECT q.type, s.id AS sign_id, s.word FROM questions q
           LEFT JOIN signs s ON s.id = q.target_sign_id WHERE q.id = %s""",
        (answer.question_id,))
    q = cur.fetchone()
    solution = {"sign_id": q["sign_id"], "word": q["word"]}

    if q["type"] in ("sign_to_word_choice", "word_to_sign_choice"):
        if answer.sign_id is None:
            raise HTTPException(422, "Send sign_id")
        return answer.sign_id == q["sign_id"], solution

    if q["type"] == "sign_to_word_typing":
        if answer.text is None:
            raise HTTPException(422, "Send text")
        cur.execute("SELECT alias::text AS alias FROM sign_aliases WHERE sign_id = %s", (q["sign_id"],))
        accepted = {key(q["word"])} | {key(r["alias"]) for r in cur.fetchall()}
        return key(answer.text) in accepted, solution

    if q["type"] == "match_pairs":
        if not answer.pairs:
            raise HTTPException(422, "Send pairs")
        cur.execute("SELECT sign_id FROM question_options WHERE question_id = %s", (answer.question_id,))
        expected = {(r["sign_id"], r["sign_id"]) for r in cur.fetchall()}
        tried = {(p.video_sign_id, p.word_sign_id) for p in answer.pairs}
        return tried == expected, {"pairs": [s for s, _ in sorted(expected)]}

    if answer.passed is None:
        raise HTTPException(422, "Send passed")
    return answer.passed, solution


def submit_answer(cur, user_id, attempt_id, answer):
    hearts = lessons.refresh_hearts(cur, user_id)  # locks the user's row first
    attempt = lock_attempt(cur, user_id, attempt_id)
    if answer.question_id not in attempt_questions(cur, user_id, attempt["level_id"]):
        raise HTTPException(400, "That question is not part of this level")
    cur.execute("SELECT 1 FROM question_attempts WHERE attempt_id = %s AND question_id = %s",
                (attempt_id, answer.question_id))
    if cur.fetchone():
        raise HTTPException(409, "Question already answered")

    correct, solution = check(cur, answer)
    cur.execute("INSERT INTO question_attempts (attempt_id, question_id, is_correct) VALUES (%s, %s, %s)",
                (attempt_id, answer.question_id, correct))
    cur.execute(
        """INSERT INTO user_question_stats AS s
               (user_id, question_id, wrong_count, correct_count, last_wrong_at)
           VALUES (%(user)s, %(q)s, %(wrong)s, %(right)s, CASE WHEN %(wrong)s = 1 THEN now() END)
           ON CONFLICT (user_id, question_id) DO UPDATE SET
               wrong_count = s.wrong_count + %(wrong)s,
               correct_count = s.correct_count + %(right)s,
               last_wrong_at = COALESCE(EXCLUDED.last_wrong_at, s.last_wrong_at),
               last_attempted_at = now()""",
        {"user": user_id, "q": answer.question_id, "wrong": int(not correct), "right": int(correct)})

    status = "in_progress"
    if not correct:
        hearts = max(0, hearts - 1)
        cur.execute("UPDATE user_stats SET hearts = %s WHERE user_id = %s", (hearts, user_id))
        if hearts == 0:
            status = "failed"
            cur.execute("UPDATE level_attempts SET status = 'failed' WHERE id = %s", (attempt_id,))
    return {"correct": correct, "solution": solution, "hearts": hearts, "attempt_status": status}


def next_streak(current, last_date, freezes, today):
    """Return (new streak, freezes used) when a level is finished today."""
    if last_date is not None and last_date >= today:
        return max(current, 1), 0
    if last_date is not None:
        missed = (today - last_date).days - 1
        if missed <= freezes:
            return current + 1, missed
    return 1, 0


def finish_level(cur, user_id, attempt_id):
    lessons.refresh_hearts(cur, user_id)
    attempt = lock_attempt(cur, user_id, attempt_id)
    level_id = attempt["level_id"]
    total = len(attempt_questions(cur, user_id, level_id))
    cur.execute("""SELECT count(*) AS answered, count(*) FILTER (WHERE is_correct) AS correct
                   FROM question_attempts WHERE attempt_id = %s""", (attempt_id,))
    result = cur.fetchone()
    if result["answered"] < total:
        raise HTTPException(409, f"Only {result['answered']} of {total} questions answered")

    cur.execute("SELECT xp_reward FROM levels WHERE id = %s", (level_id,))
    xp = cur.fetchone()["xp_reward"]
    cur.execute(
        """SELECT (now() AT TIME ZONE u.timezone)::date AS today, s.streak_current,
                  s.streak_last_date, s.streak_freezes
           FROM users u JOIN user_stats s ON s.user_id = u.id WHERE u.id = %s""", (user_id,))
    stats = cur.fetchone()
    today = stats["today"]
    streak, used = next_streak(stats["streak_current"], stats["streak_last_date"],
                               stats["streak_freezes"], today)

    for days_ago in range(1, used + 1):
        cur.execute(
            """INSERT INTO user_daily_activity (user_id, activity_date, freeze_used)
               VALUES (%s, %s, TRUE)
               ON CONFLICT (user_id, activity_date) DO UPDATE SET freeze_used = TRUE""",
            (user_id, today - timedelta(days=days_ago)))
    cur.execute(
        """UPDATE user_stats SET xp_total = xp_total + %(xp)s, streak_current = %(streak)s,
               streak_longest = GREATEST(streak_longest, %(streak)s),
               streak_last_date = %(today)s, streak_freezes = streak_freezes - %(used)s
           WHERE user_id = %(user)s RETURNING xp_total""",
        {"xp": xp, "streak": streak, "today": today, "used": used, "user": user_id})
    xp_total = cur.fetchone()["xp_total"]
    cur.execute(
        """INSERT INTO user_daily_activity AS d (user_id, activity_date, xp_earned, levels_completed)
           VALUES (%s, %s, %s, 1)
           ON CONFLICT (user_id, activity_date) DO UPDATE SET
               xp_earned = d.xp_earned + EXCLUDED.xp_earned,
               levels_completed = d.levels_completed + 1""",
        (user_id, today, xp))
    cur.execute(
        """INSERT INTO user_level_progress AS p (user_id, level_id, best_correct)
           VALUES (%s, %s, %s)
           ON CONFLICT (user_id, level_id) DO UPDATE SET
               times_completed = p.times_completed + 1,
               best_correct = GREATEST(p.best_correct, EXCLUDED.best_correct),
               last_completed_at = now()""",
        (user_id, level_id, result["correct"]))
    cur.execute("UPDATE level_attempts SET status = 'completed', xp_earned = %s WHERE id = %s",
                (xp, attempt_id))
    return {"correct": result["correct"], "total": total, "xp_earned": xp,
            "xp_total": xp_total, "streak": streak}