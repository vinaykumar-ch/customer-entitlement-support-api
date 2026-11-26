-- Mock "usage warehouse" (Snowflake stand-in). Loaded into SQLite by the mock service.
CREATE TABLE IF NOT EXISTS usage_monthly (
  account_id    TEXT    NOT NULL,
  month         TEXT    NOT NULL,          -- YYYY-MM
  protected_tb  REAL    NOT NULL,
  api_calls     INTEGER NOT NULL,
  active_users  INTEGER NOT NULL,
  PRIMARY KEY (account_id, month)
);

INSERT INTO usage_monthly VALUES
 ('ACC-007','2026-08',398.1,1102344,81),
 ('ACC-007','2026-09',412.5,1203331,87),
 ('ACC-007','2026-10',430.2,1254120,90),
 ('ACC-077','2026-09',150.0,402210,40),
 ('ACC-077','2026-10',151.7,410022,41),
 ('ACC-012','2026-09',88.4,220114,25),
 ('ACC-012','2026-10',90.1,231877,26),
 ('ACC-021','2026-10',64.0,98012,19),
 ('ACC-033','2026-09',301.3,880412,66),
 ('ACC-033','2026-10',297.9,861004,64),
 ('ACC-045','2026-10',512.6,1730021,120),
 ('ACC-058','2026-10',12.3,15020,6),
 ('ACC-064','2026-08',205.0,600120,55),
 ('ACC-064','2026-09',201.2,588003,52),
 ('ACC-064','2026-10',176.4,510877,44),
 ('ACC-070','2026-10',77.7,190200,21);
