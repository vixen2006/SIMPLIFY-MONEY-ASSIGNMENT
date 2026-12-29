# AI Disclosure

This project was built with AI assistance (Kiro / Claude). This document records
one specific case where the AI-generated output was wrong or worse than the
corrected version, showing both.

---

## Case: Scheduler off-by-one — wrong date used for "today"

### What the AI generated

The original `run_due_instalments` function called `today()` internally to decide
which instalments were due:

```python
async def run_due_instalments(sip_id: int) -> list[InstalmentResponse]:
    ...
    day_today = today()   # read the clock here, inside the function
    due_dates = []
    d = current_due
    while d <= day_today:
        due_dates.append(d)
        d = _advance_due(d, sip["frequency"])
```

The `/demo/advance-day` route called `advance_fake_day()` first (which incremented
the clock), then called `run_all_due_instalments()`:

```python
new_date = advance_fake_day()          # clock moves from Jan 15 → Jan 16
instalments = await run_all_due_instalments()   # today() now returns Jan 16
```

Because the clock had already moved to Jan 16 when the scheduler ran, a SIP with
`next_due = Jan 15` saw `due_dates = [Jan 15, Jan 16]` — two entries instead of
one. This caused the scheduler to produce one skip + one complete on the first
advance, and all tests that expected `len(instalments_run) == 1` failed.

### Why it was wrong

The scheduler and the demo clock were reading the same mutable global at different
moments. `advance_fake_day()` mutated the clock, then the scheduler read it and
saw the already-incremented value. The result was that every advance produced one
extra "due" date that shouldn't have been there.

### The corrected version

`run_due_instalments` and `run_all_due_instalments` now take an explicit `as_of`
parameter. The route captures the date before any other logic runs and passes it
straight through:

```python
async def run_due_instalments(sip_id: int, as_of: datetime.date) -> list[InstalmentResponse]:
    ...
    due_dates = []
    d = current_due
    while d <= as_of:          # uses the caller-supplied date, not today()
        due_dates.append(d)
        d = _advance_due(d, sip["frequency"])
```

```python
# In the route:
new_date = advance_fake_day()
instalments = await run_all_due_instalments(as_of=new_date)
```

The scheduler now never reads the clock itself. The caller owns the date and passes
it in, so there is no race between "advance" and "schedule". Several related tests
also had their expected values corrected once the root cause was fixed — they had
been written to match the wrong behaviour.

### What this illustrates

AI-generated code can produce subtle timing bugs when a function reads shared
mutable state (like a fake clock) instead of receiving its inputs explicitly.
The bug only became visible when the tests ran, and the fix required understanding
why the scheduler was seeing one extra date — not just adjusting assertions to
match the wrong output.
