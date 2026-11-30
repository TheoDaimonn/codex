"""File-based adaptations of two public Hugging Face evaluation datasets."""

import json
import random
import re

from install import checked_data


def sample(rows, seed, limit):
    rows = list(rows)
    random.Random(seed).shuffle(rows)
    return rows[:limit]


def bfcl_cases(seed, limit):
    questions = [json.loads(line) for line in checked_data("bfcl").splitlines()]
    references = {
        row["id"]: row["ground_truth"]
        for row in map(json.loads, checked_data("bfcl-answers").splitlines())
    }
    cases = []
    for row in sample(questions, seed, limit):
        (reference,) = references[row["id"]]
        cases.append(
            {
                "id": row["id"],
                "prompt": "Read request.json. Select one of the listed functions for the user request. "
                'Write answer.json as {"name":"function.name","arguments":{...}} with JSON '
                "values for its arguments. Omit unused optional arguments. Keep request.json unchanged.",
                "files": {
                    "request.json": {
                        "messages": row["question"][0],
                        "functions": row["function"],
                    }
                },
                "expected_changes": {},
                "call_reference": reference,
            }
        )
    return cases


def matches_value(reference, actual):
    # BFCL represents each dictionary field by a list of allowed values.
    # An empty string at that level allows omitting the field.
    if isinstance(reference, dict):
        if not isinstance(actual, dict) or actual.keys() - reference.keys():
            return False
        for key, allowed in reference.items():
            if key not in actual:
                if "" not in allowed:
                    return False
            elif not any(v != "" and matches_value(v, actual[key]) for v in allowed):
                return False
        return True
    if isinstance(reference, list):
        return (
            isinstance(actual, list)
            and len(reference) == len(actual)
            and all(matches_value(v, a) for v, a in zip(reference, actual))
        )
    if isinstance(reference, bool) or isinstance(actual, bool):
        return actual is reference
    return actual == reference


def matches_call(reference, output):
    ((name, arguments),) = reference.items()
    return (
        isinstance(output, dict)
        and output.keys() == {"name", "arguments"}
        and output["name"] == name
        and matches_value(arguments, output["arguments"])
    )


def longmemeval_cases(seed, limit):
    rows = json.loads(checked_data("longmemeval"))
    eligible = (
        r
        for r in rows
        if not r["question_id"].endswith("_abs")
        and re.fullmatch(r"[0-9]+", str(r["answer"]))
    )
    cases = []
    for row in sample(eligible, seed, limit):
        # The source also has per-turn answer flags and IDs of evidence sessions.
        # Only the dated conversation text belongs in the agent's workspace.
        sessions = [
            {
                "date": date,
                "messages": [
                    {"role": turn["role"], "content": turn["content"]} for turn in turns
                ],
            }
            for date, turns in zip(row["haystack_dates"], row["haystack_sessions"])
        ]
        cases.append(
            {
                "id": row["question_id"],
                "prompt": "Read history.json and answer the question using its dated sessions. Write "
                'answer.json with just an "answer" field containing a JSON integer. '
                "Keep history.json unchanged.",
                "files": {
                    "history.json": {
                        "question": row["question"],
                        "question_date": row["question_date"],
                        "sessions": sessions,
                    }
                },
                "expected_changes": {"answer.json": {"answer": int(row["answer"])}},
            }
        )
    return cases
