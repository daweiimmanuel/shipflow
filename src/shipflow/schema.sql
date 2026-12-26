CREATE TABLE customers (
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  email_domain TEXT NOT NULL UNIQUE,
  contact_email TEXT NOT NULL,
  address TEXT NOT NULL,
  zone INTEGER NOT NULL,
  delivery_notes TEXT NOT NULL DEFAULT '',
  version INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE products (
  sku TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  size TEXT NOT NULL,
  weight_gsm INTEGER NOT NULL,
  sheets_per_ream INTEGER NOT NULL,
  reams_per_carton INTEGER NOT NULL,
  cartons_per_pallet INTEGER NOT NULL,
  carton_lb INTEGER NOT NULL,
  price_cents INTEGER NOT NULL,          -- per carton
  version INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE product_aliases (
  customer_id TEXT NOT NULL REFERENCES customers(id),
  alias TEXT NOT NULL,
  sku TEXT NOT NULL REFERENCES products(sku),
  PRIMARY KEY (customer_id, alias)
);

CREATE TABLE freight_rates (
  id INTEGER PRIMARY KEY,
  carrier TEXT NOT NULL,
  mode TEXT NOT NULL CHECK (mode IN ('parcel', 'LTL', 'FTL')),
  zone INTEGER NOT NULL,
  min_lb INTEGER NOT NULL,
  max_lb INTEGER NOT NULL,
  base_cents INTEGER NOT NULL,
  cents_per_lb INTEGER NOT NULL,
  transit_days INTEGER NOT NULL,
  liftgate_cents INTEGER,                -- NULL: liftgate not available
  rate_type TEXT NOT NULL DEFAULT 'firm' CHECK (rate_type IN ('firm', 'spot')),
  valid_from TEXT,                       -- spot only, compared with the ship date
  valid_until TEXT,
  version INTEGER NOT NULL DEFAULT 1
);

-- capacity: matching firm rates cannot be booked. congestion: matching trips take longer.
CREATE TABLE disruptions (
  id INTEGER PRIMARY KEY,
  kind TEXT NOT NULL CHECK (kind IN ('capacity', 'congestion')),
  zone INTEGER NOT NULL,
  carrier TEXT,                          -- NULL: every carrier
  mode TEXT,                             -- NULL: every mode
  starts_on TEXT NOT NULL,
  ends_on TEXT NOT NULL,
  delay_days INTEGER NOT NULL DEFAULT 0,
  note TEXT NOT NULL
);

CREATE TABLE orders (
  id TEXT PRIMARY KEY,
  customer_id TEXT NOT NULL REFERENCES customers(id),
  po_number TEXT NOT NULL,
  needed_by TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'confirmed',
  version INTEGER NOT NULL DEFAULT 1,
  UNIQUE (customer_id, po_number)
);

CREATE TABLE order_lines (
  order_id TEXT NOT NULL REFERENCES orders(id),
  sku TEXT NOT NULL REFERENCES products(sku),
  cartons INTEGER NOT NULL CHECK (cartons > 0),
  price_cents INTEGER NOT NULL,
  PRIMARY KEY (order_id, sku)
);

-- One row per delivery. A split order has two.
CREATE TABLE shipments (
  id INTEGER PRIMARY KEY,
  order_id TEXT NOT NULL REFERENCES orders(id),
  seq INTEGER NOT NULL,
  lines TEXT NOT NULL,                   -- {"SKU": cartons}
  rate_id INTEGER NOT NULL REFERENCES freight_rates(id),
  cost_cents INTEGER NOT NULL,
  trucks INTEGER NOT NULL,
  liftgate INTEGER NOT NULL,
  closed_weekdays TEXT NOT NULL,
  ship_date TEXT NOT NULL,
  eta TEXT NOT NULL,
  UNIQUE (order_id, seq)
);

-- What the mill reports when it cannot finish an order in one go.
CREATE TABLE production_updates (
  id INTEGER PRIMARY KEY,
  order_id TEXT NOT NULL REFERENCES orders(id),
  reported_on TEXT NOT NULL,
  ready TEXT NOT NULL,                   -- {"SKU": cartons}
  rest_ready_on TEXT NOT NULL
);

-- Opened by exceptions.scan, never by an agent. Handled once a proposal for it is approved.
CREATE TABLE exceptions (
  id INTEGER PRIMARY KEY,
  kind TEXT NOT NULL CHECK (kind IN ('shortage', 'delay')),
  order_id TEXT NOT NULL REFERENCES orders(id),
  source TEXT NOT NULL UNIQUE,
  details TEXT NOT NULL
);

CREATE TABLE emails (
  id TEXT PRIMARY KEY,
  sender TEXT NOT NULL,
  subject TEXT NOT NULL,
  body TEXT NOT NULL,
  received_at TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'new'
);

CREATE TABLE runs (
  id TEXT PRIMARY KEY,
  email_id TEXT REFERENCES emails(id),
  exception_id INTEGER REFERENCES exceptions(id),
  mode TEXT NOT NULL CHECK (mode IN ('live', 'replay')),
  prompt_version TEXT NOT NULL,
  model TEXT NOT NULL,
  status TEXT NOT NULL,
  error TEXT,
  cost_usd REAL,
  started_at TEXT NOT NULL
);

-- What the agents did in a run, for the reviewer.
CREATE TABLE run_events (
  run_id TEXT NOT NULL REFERENCES runs(id),
  seq INTEGER NOT NULL,
  agent TEXT NOT NULL,
  type TEXT NOT NULL,
  tool TEXT,
  input TEXT,
  output TEXT,
  is_error INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (run_id, seq)
);

-- Written by agents. A human decision is a separate row in `decisions`.
CREATE TABLE proposals (
  id INTEGER PRIMARY KEY,
  run_id TEXT NOT NULL,
  email_id TEXT REFERENCES emails(id),
  parent_id INTEGER REFERENCES proposals(id),
  exception_id INTEGER REFERENCES exceptions(id),
  kind TEXT NOT NULL,
  payload TEXT NOT NULL,
  evidence TEXT NOT NULL DEFAULT '[]',
  base_versions TEXT NOT NULL DEFAULT '{}',
  status TEXT NOT NULL DEFAULT 'pending',
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

-- The agent connection may INSERT here, and SQLite authorises INSERT OR REPLACE
-- the same way. Without this trigger an agent could overwrite a proposal, or
-- create one that is already approved.
CREATE TRIGGER proposals_append_only BEFORE INSERT ON proposals
WHEN NEW.status <> 'pending' OR EXISTS (SELECT 1 FROM proposals WHERE id = NEW.id)
BEGIN
  SELECT RAISE(ABORT, 'proposals are append-only and start pending');
END;

CREATE TABLE decisions (
  proposal_id INTEGER PRIMARY KEY REFERENCES proposals(id),
  status TEXT NOT NULL CHECK (status IN ('approved', 'rejected', 'stale', 'cancelled')),
  reason TEXT NOT NULL DEFAULT '',
  actor TEXT NOT NULL,
  applied_order_id TEXT REFERENCES orders(id),
  applied_version INTEGER,
  stale TEXT NOT NULL DEFAULT '[]',
  decided_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

-- Approved customer messages. Nothing in this project sends them.
CREATE TABLE outbox (
  id INTEGER PRIMARY KEY,
  proposal_id INTEGER NOT NULL UNIQUE REFERENCES proposals(id),
  order_id TEXT NOT NULL REFERENCES orders(id),
  recipient TEXT NOT NULL,
  subject TEXT NOT NULL,
  body TEXT NOT NULL
);

CREATE TABLE audit_log (
  id INTEGER PRIMARY KEY,
  proposal_id INTEGER NOT NULL REFERENCES proposals(id),
  actor TEXT NOT NULL,
  entity TEXT NOT NULL,
  before TEXT,
  after TEXT NOT NULL,
  at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
