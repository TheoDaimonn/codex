CREATE TABLE thread_goal_steps (
    revision INTEGER PRIMARY KEY,
    thread_id TEXT NOT NULL REFERENCES thread_goals(thread_id) ON DELETE CASCADE,
    goal_id TEXT NOT NULL,
    turn_id TEXT NOT NULL,
    call_id TEXT NOT NULL,
    tool TEXT NOT NULL,
    next_step TEXT,
    waiting INTEGER NOT NULL DEFAULT 0,
    UNIQUE (thread_id, goal_id, turn_id, call_id)
);
CREATE INDEX thread_goal_steps_recent ON thread_goal_steps(thread_id, goal_id, revision DESC);
CREATE TRIGGER thread_goal_steps_replaced AFTER UPDATE OF goal_id ON thread_goals
WHEN OLD.goal_id <> NEW.goal_id BEGIN
    DELETE FROM thread_goal_steps WHERE thread_id = OLD.thread_id;
    DELETE FROM thread_goal_continuation_deferrals WHERE thread_id = OLD.thread_id;
END;
