import json
from collections import defaultdict
from datetime import date, timedelta


def weekday(day):
    return day.isoweekday() % 7


def exercise_name_key(name):
    return " ".join(name.casefold().split())


def workout_progress(entries, routine):
    routine_days = {entry["weekday"] for entry in entries}
    planned = set().union(*(routine[day]["exercises"] for day in routine_days if day in routine))
    finished = sum(entry["all_sets"] != 0 for entry in entries)
    fraction = None
    if planned and all(entry["exercise"] in planned for entry in entries):
        fraction = round(100 * finished / len(planned))
    return {"exercises": len(entries), "percent": fraction,
            "title": " + ".join(routine[day]["title"] for day in sorted(routine_days) if day in routine)}


def strength_progress(loads, start):
    daily = {"estimated": {}, "weight": {}}
    for row in loads:
        if not row["weight"] or row["training_date"] < start:
            continue
        name, day = row["name"], row["training_date"]
        exercise = exercise_name_key(name)
        weight = row["weight"] / 100
        values = {"weight": weight}
        if row["repetitions_by_set"]:
            repeats = [value for value in json.loads(row["repetitions_by_set"]) if value is not None and 1 <= value <= 12]
            if repeats:
                largest = max(repeats)
                values["estimated"] = weight if largest == 1 else weight * (1 + largest / 30)
        for kind, value in values.items():
            history = daily[kind].setdefault(exercise, {})
            current = history.get(day)
            if current is None or value > current[1]:
                history[day] = (name, value)

    kind = "estimated" if daily["estimated"] else "weight"
    comparisons = []
    for history in daily[kind].values():
        dates = sorted(history, reverse=True)
        latest = dates[0]
        name, value = history[latest]
        previous = history[dates[1]][1] if len(dates) > 1 else None
        comparisons.append({"name": name, "date": latest, "kg": round(value, 2),
                            "previous": None if previous is None else round(previous, 2)})
    comparisons.sort(key=lambda lift: (lift["date"], lift["kg"]), reverse=True)
    return {"kind": kind, "lifts": comparisons[:3]}


def attendance_summary(day, first_day, session_dates, scheduled):
    attendance = {"days": 0, "recorded": 0, "percent": None}
    if first_day and scheduled:
        start = max(day - timedelta(days=29), date.fromisoformat(first_day))
        for offset in range((day - start).days + 1):
            current = start + timedelta(days=offset)
            registered = current.isoformat() in session_dates
            if weekday(current) in scheduled and (current < day or registered):
                attendance["days"] += 1
                attendance["recorded"] += registered
        if attendance["days"]:
            attendance["percent"] = round(100 * attendance["recorded"] / attendance["days"])
    return attendance


def training_stats(day, first_day, loads, slots, routine):
    sessions = defaultdict(list)
    for row in loads:
        if row["athlete_recorded"]:
            sessions[row["training_date"]].append(row)

    scheduled = {slot["weekday"] for slot in slots} or set(routine)
    attendance = attendance_summary(day, first_day, sessions, scheduled)

    last_training = None
    if sessions:
        latest = max(sessions)
        last_training = {"date": latest, **workout_progress(sessions[latest], routine)}

    week_start = day - timedelta(days=day.weekday())
    adherence = []
    for offset in range(7):
        current = week_start + timedelta(days=offset)
        iso = current.isoformat()
        dow = weekday(current)
        entries = sessions.get(iso)
        if dow not in scheduled and not entries:
            continue
        title = routine.get(dow, {}).get("title", "Entrenamiento")
        if entries:
            progress = workout_progress(entries, routine)
            title = progress["title"] or title
            state = "done" if progress["percent"] == 100 else "logged" if progress["percent"] is None else "partial"
        else:
            state = "pending" if current >= day else "missing"
        adherence.append({"date": iso, "weekday": dow, "title": title, "state": state})

    return {"attendance": attendance, "last_training": last_training, "adherence": adherence,
            "strength": strength_progress(loads, (day - timedelta(days=179)).isoformat())}
