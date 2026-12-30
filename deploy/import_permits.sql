-- Import permits (shipper → consignee validity), edited in the PWA's Izin Impor
-- screen. The worker also creates this table (core/db.py SCHEMA) and reminds a
-- month before valid_until. Same definition here so either can run first.

CREATE TABLE IF NOT EXISTS public.import_permits (
    shipper      text NOT NULL,
    consignee    text NOT NULL,
    valid_from   text,
    valid_until  text NOT NULL,
    reminded_for text,
    PRIMARY KEY (shipper, consignee)
);

ALTER TABLE public.import_permits ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS app_rw ON public.import_permits;
CREATE POLICY app_rw ON public.import_permits
    FOR ALL TO authenticated USING (true) WITH CHECK (true);

NOTIFY pgrst, 'reload schema';
