-- One row per signed delivery from Meta, kept until the office confirms it has stored it (or 7 days pass).
create table if not exists deliveries (
  id integer primary key autoincrement,
  body text not null,
  received_at integer not null
);
create index if not exists deliveries_received_at on deliveries (received_at);
