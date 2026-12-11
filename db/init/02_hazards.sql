-- The hazards a disaster may name follow rules.yaml. A database created before the earthquake
-- was added refuses it; this replaces the check. Safe to run more than once.
ALTER TABLE disasters DROP CONSTRAINT IF EXISTS disasters_hazard_check;
ALTER TABLE disasters ADD CONSTRAINT disasters_hazard_check
    CHECK (hazard IN ('typhoon','flood','heatwave','earthquake'));
