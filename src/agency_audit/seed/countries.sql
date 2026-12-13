-- Seed data: 44 European countries, in discovery order
-- (see migrations/010_add_country_discovery_rank.sql), with the slug of each
-- label in the dashboard URLs (see migrations/022_add_country_slug.sql).

INSERT INTO countries (iso, label, slug, active, discovery_rank) VALUES
    -- EU
    ('ES', 'Spain', 'spain', true, 1),
    ('BE', 'Belgium', 'belgium', true, 2),
    ('BG', 'Bulgaria', 'bulgaria', true, 3),
    ('DE', 'Germany', 'germany', false, 4),
    ('FR', 'France', 'france', false, 5),
    ('IT', 'Italy', 'italy', false, 6),
    ('PL', 'Poland', 'poland', false, 7),
    ('RO', 'Romania', 'romania', false, 8),
    ('NL', 'Netherlands', 'netherlands', false, 9),
    ('CZ', 'Czechia', 'czechia', false, 10),
    ('PT', 'Portugal', 'portugal', false, 11),
    ('SE', 'Sweden', 'sweden', false, 12),
    ('GR', 'Greece', 'greece', false, 13),
    ('HU', 'Hungary', 'hungary', false, 14),
    ('AT', 'Austria', 'austria', false, 15),
    ('DK', 'Denmark', 'denmark', false, 16),
    ('FI', 'Finland', 'finland', false, 17),
    ('IE', 'Ireland', 'ireland', false, 18),
    ('SK', 'Slovakia', 'slovakia', false, 19),
    ('HR', 'Croatia', 'croatia', false, 20),
    ('LT', 'Lithuania', 'lithuania', false, 21),
    ('SI', 'Slovenia', 'slovenia', false, 22),
    ('LV', 'Latvia', 'latvia', false, 23),
    ('EE', 'Estonia', 'estonia', false, 24),
    ('CY', 'Cyprus', 'cyprus', false, 25),
    ('LU', 'Luxembourg', 'luxembourg', false, 26),
    ('MT', 'Malta', 'malta', false, 27),
    -- EFTA
    ('CH', 'Switzerland', 'switzerland', false, 28),
    ('NO', 'Norway', 'norway', false, 29),
    ('IS', 'Iceland', 'iceland', false, 30),
    ('LI', 'Liechtenstein', 'liechtenstein', false, 31),
    -- Other European countries
    ('RS', 'Serbia', 'serbia', true, 32),
    ('TR', 'Turkiye', 'turkiye', false, 33),
    ('GB', 'United Kingdom', 'united-kingdom', false, 34),
    ('UA', 'Ukraine', 'ukraine', false, 35),
    ('BA', 'Bosnia and Herzegovina', 'bosnia-and-herzegovina', false, 36),
    ('MD', 'Moldova', 'moldova', false, 37),
    ('AL', 'Albania', 'albania', false, 38),
    ('MK', 'North Macedonia', 'north-macedonia', false, 39),
    ('XK', 'Kosovo', 'kosovo', false, 40),
    ('ME', 'Montenegro', 'montenegro', false, 41),
    ('AD', 'Andorra', 'andorra', false, 42),
    ('MC', 'Monaco', 'monaco', false, 43),
    ('SM', 'San Marino', 'san-marino', false, 44)
ON CONFLICT (iso) DO NOTHING;
