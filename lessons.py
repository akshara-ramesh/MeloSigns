"""Everything needed to start a level. Each function takes an open database cursor
that returns rows as dictionaries."""
import os
import random
from functools import lru_cache

import boto3
from botocore.config import Config
from fastapi import HTTPException

MAX_HEARTS = 5
MAX_WEBCAM = 3


def refresh_hearts(cur, user_id):
    """Give back hearts earned since the last update (one per interval)."""
    minutes = int(os.getenv("HEART_REGEN_MINUTES", "240"))
    cur.execute(
        """SELECT hearts, FLOOR(EXTRACT(EPOCH FROM now() - hearts_updated_at) / %s)::int AS gained
           FROM user_stats WHERE user_id = %s FOR UPDATE""",
        (minutes * 60, user_id))
    row = cur.fetchone()
    if row is None:
        raise HTTPException(404, "Profile not found")
    hearts = min(MAX_HEARTS, row["hearts"] + row["gained"])
    if hearts == MAX_HEARTS:
        cur.execute("UPDATE user_stats SET hearts = %s, hearts_updated_at = now() WHERE user_id = %s",
                    (hearts, user_id))
    elif row["gained"] > 0:
        cur.execute(
            """UPDATE user_stats SET hearts = %s,
                   hearts_updated_at = hearts_updated_at + make_interval(mins => %s)
               WHERE user_id = %s""",
            (hearts, row["gained"] * minutes, user_id))
    return hearts


def get_playable_level(cur, user_id, level_id):
    """Return the level if the user may play it, otherwise raise an error."""
    cur.execute(
        """SELECT l.id, l.kind, u.id AS unit_id, u.kind AS unit_kind, u.section_id,
                  p.level_id IS NOT NULL AS completed
           FROM levels l
           JOIN units u ON u.id = l.unit_id
           JOIN sections s ON s.id = u.section_id
           LEFT JOIN user_level_progress p ON p.level_id = l.id AND p.user_id = %s
           WHERE l.kind IN ('standard', 'personalized')
           ORDER BY s.display_order, u.display_order, l.level_number""",
        (user_id,))
    previous_done = True
    for row in cur.fetchall():
        if row["id"] == level_id:
            if row["completed"] or previous_done:
                return row
            raise HTTPException(403, "This level is locked")
        previous_done = row["completed"]
    raise HTTPException(404, "Level not found")


def words_in(cur, question_ids):
    """The signs each question uses (match pairs use several)."""
    cur.execute(
        """SELECT q.id, q.target_sign_id AS sign_id FROM questions q
           WHERE q.id = ANY(%(ids)s) AND q.target_sign_id IS NOT NULL
           UNION ALL
           SELECT q.id, o.sign_id FROM questions q
           JOIN question_options o ON o.question_id = q.id
           WHERE q.id = ANY(%(ids)s) AND q.type = 'match_pairs'""",
        {"ids": question_ids})
    result = {}
    for row in cur.fetchall():
        result.setdefault(row["id"], set()).add(row["sign_id"])
    return result


def build_personalized(cur, user_id, level):
    """Pick 10 questions (most missed first) and save them for this user."""
    # a standard unit uses its own questions; a review unit uses the whole section
    if level["unit_kind"] == "standard":
        scope, value = "u.id = %(value)s", level["unit_id"]
    else:
        scope, value = "u.section_id = %(value)s AND u.kind = 'standard'", level["section_id"]
    params = {"value": value, "user": user_id, "level": level["id"], "unit": level["unit_id"]}

    # questions already used in this unit's other personalized levels
    cur.execute(
        """SELECT p.question_id FROM personalized_level_questions p
           JOIN levels l ON l.id = p.level_id
           WHERE p.user_id = %(user)s AND l.unit_id = %(unit)s AND l.id <> %(level)s""",
        params)
    used_before = {r["question_id"] for r in cur.fetchall()}

    chosen, words, has_match = [], set(), False

    if os.getenv("WEBCAM_ENABLED", "false").lower() == "true":
        cur.execute(
            f"""SELECT q.id, q.target_sign_id,
                       (SELECT count(*) FROM personalized_level_questions p
                        JOIN questions q2 ON q2.id = p.question_id
                        WHERE p.user_id = %(user)s AND p.level_id <> %(level)s
                          AND q2.target_sign_id = q.target_sign_id
                          AND q2.type = 'word_to_sign_webcam') AS times
                FROM questions q
                JOIN levels l ON l.id = q.level_id AND l.kind = 'pool'
                JOIN units u ON u.id = l.unit_id
                WHERE {scope}
                ORDER BY times, random()""",
            params)
        for row in cur.fetchall():
            if len(chosen) < MAX_WEBCAM and row["target_sign_id"] not in words:
                chosen.append(row["id"])
                words.add(row["target_sign_id"])

    cur.execute(
        f"""SELECT q.id, q.type FROM questions q
            JOIN levels l ON l.id = q.level_id AND l.kind = 'standard'
            JOIN units u ON u.id = l.unit_id
            LEFT JOIN user_question_stats s ON s.question_id = q.id AND s.user_id = %(user)s
            WHERE {scope}
            ORDER BY COALESCE(s.wrong_count, 0) DESC, random()""",
        params)
    candidates = cur.fetchall()
    signs = words_in(cur, [c["id"] for c in candidates])

    # first pass avoids repeats from earlier levels; second pass allows them
    for allow_repeat in (False, True):
        for c in candidates:
            if len(chosen) == 10:
                break
            if c["id"] in chosen or (c["id"] in used_before and not allow_repeat):
                continue
            is_match = c["type"] == "match_pairs"
            if (is_match and has_match) or signs[c["id"]] & words:
                continue
            chosen.append(c["id"])
            words |= signs[c["id"]]
            has_match = has_match or is_match

    random.shuffle(chosen)
    cur.execute("DELETE FROM personalized_level_questions WHERE user_id = %s AND level_id = %s",
                (user_id, level["id"]))
    for order, question_id in enumerate(chosen, 1):
        cur.execute(
            """INSERT INTO personalized_level_questions (user_id, level_id, display_order, question_id)
               VALUES (%s, %s, %s, %s)""",
            (user_id, level["id"], order, question_id))
    return chosen


@lru_cache
def storage():
    return boto3.client(
        "s3",
        endpoint_url=os.environ["B2_ENDPOINT"],
        region_name=os.environ["B2_REGION"],
        aws_access_key_id=os.environ["B2_KEY_ID"],
        aws_secret_access_key=os.environ["B2_APPLICATION_KEY"],
        config=Config(signature_version="s3v4"),
    )


def video_link(path):
    """A temporary (1 hour) link to a video in the private bucket."""
    return storage().generate_presigned_url(
        "get_object", Params={"Bucket": os.environ["B2_BUCKET"], "Key": path}, ExpiresIn=3600)


def question_details(cur, question_ids):
    """Turn question ids (in order) into what the frontend needs to show."""
    cur.execute(
        """SELECT q.id, q.type, s.id AS sign_id, s.word, s.video_url
           FROM questions q LEFT JOIN signs s ON s.id = q.target_sign_id
           WHERE q.id = ANY(%s)""", (question_ids,))
    questions = {r["id"]: r for r in cur.fetchall()}
    cur.execute(
        """SELECT o.question_id, s.id AS sign_id, s.word, s.video_url
           FROM question_options o JOIN signs s ON s.id = o.sign_id
           WHERE o.question_id = ANY(%s)""", (question_ids,))
    options = {}
    for row in cur.fetchall():
        options.setdefault(row["question_id"], []).append(row)

    result = []
    for question_id in question_ids:
        q = questions[question_id]
        opts = options.get(question_id, [])
        random.shuffle(opts)
        item = {"question_id": question_id, "type": q["type"]}
        if q["type"] == "sign_to_word_choice":
            item["video_url"] = video_link(q["video_url"])
            item["options"] = [{"sign_id": o["sign_id"], "word": o["word"]} for o in opts]
        elif q["type"] == "word_to_sign_choice":
            item["word"] = q["word"]
            item["options"] = [{"sign_id": o["sign_id"], "video_url": video_link(o["video_url"])}
                               for o in opts]
        elif q["type"] == "sign_to_word_typing":
            item["video_url"] = video_link(q["video_url"])
        elif q["type"] == "word_to_sign_webcam":
            item["word"] = q["word"]
            item["sign_id"] = q["sign_id"]
        elif q["type"] == "match_pairs":
            item["videos"] = [{"sign_id": o["sign_id"], "video_url": video_link(o["video_url"])}
                              for o in opts]
            item["words"] = random.sample(
                [{"sign_id": o["sign_id"], "word": o["word"]} for o in opts], len(opts))
        result.append(item)
    return result


def start_level(cur, user_id, level_id):
    hearts = refresh_hearts(cur, user_id)  # also locks this user's row
    level = get_playable_level(cur, user_id, level_id)
    if hearts == 0:
        raise HTTPException(403, "No hearts left")

    if level["kind"] == "personalized":
        ids = build_personalized(cur, user_id, level)
    else:
        cur.execute("SELECT id FROM questions WHERE level_id = %s ORDER BY display_order", (level_id,))
        ids = [r["id"] for r in cur.fetchall()]

    cur.execute("UPDATE level_attempts SET status = 'abandoned' "
                "WHERE user_id = %s AND status = 'in_progress'", (user_id,))
    cur.execute("INSERT INTO level_attempts (user_id, level_id) VALUES (%s, %s) RETURNING id",
                (user_id, level_id))
    attempt_id = cur.fetchone()["id"]
    return {"attempt_id": attempt_id, "hearts": hearts,
            "questions": question_details(cur, ids)}