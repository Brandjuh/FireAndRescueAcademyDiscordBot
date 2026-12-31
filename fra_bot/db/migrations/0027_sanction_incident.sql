-- One incident, one offense: a warning and a mute for the same incident
-- point at each other. The later record names the earlier one, and does
-- not count towards removal while that earlier one does.
ALTER TABLE sanctions ADD COLUMN same_incident_as INTEGER;
