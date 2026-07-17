-- Additive, like 0002: `route` (reply | local_query | agent_task | NULL) must
-- survive a daemon restart alongside `origin` so a recovered/dispatched turn
-- still reaches AgentBridge.send_turn with the right route for the `turns`
-- table and the UI's route chip (see agent/queue.py).
ALTER TABLE turn_queue ADD COLUMN route TEXT;
