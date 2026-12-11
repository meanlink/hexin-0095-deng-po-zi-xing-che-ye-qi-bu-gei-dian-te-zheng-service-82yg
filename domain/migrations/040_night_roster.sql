-- Night warm-up roster: each kilometer segment owns a fixed near-to-far partner ladder.
CREATE TABLE night_segments (
    corridor TEXT NOT NULL,
    segment_index INTEGER NOT NULL CHECK(segment_index>=1 AND segment_index<=12),
    position INTEGER NOT NULL CHECK(position>=0 AND position<=19),
    partner_index INTEGER NOT NULL CHECK(partner_index>=0 AND partner_index<=19),
    stop TEXT NOT NULL REFERENCES trail_stops(code),
    PRIMARY KEY(corridor, segment_index, position),
    UNIQUE(corridor, stop),
    CHECK(partner_index = position + CASE WHEN position%2=0 THEN 1 ELSE -1 END)
);

CREATE INDEX night_segments_by_segment ON night_segments(corridor, segment_index, position);
