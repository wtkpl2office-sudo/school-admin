-- ==============================================================================
-- Migration: 2026-12-30 Security Fix (rls_disabled_in_public) + 2570 Year Reset
-- Project: officebkky-sketch (vzrrpxrmtjpgfbbvhjra) & Compatible Schools
-- IMPORTANT (Zero-Downtime Order):
--   1) ใส่ SUPABASE_SERVICE_ROLE_KEY ใน .env.watcher.local บนเครื่อง Local ก่อนรันไฟล์นี้
--      (เพื่อให้ Local District Watcher ยังทำงานต่อได้ทันทีโดยไม่ติด 401/RLS)
--   2) รันไฟล์นี้ใน Supabase SQL Editor เพื่อ:
--      - ปิดช่องโหว่ rls_disabled_in_public (เปิด RLS บน district_doc_queue และทุกตารางที่ยังปิดอยู่)
--      - เพิกถอนสิทธิ์ anon บน district_doc_queue (เหลือเฉพาะ authenticated และ service_role)
--      - รีเซ็ตเลขเริ่มต้น start_*_seq = 1 เพื่อเตรียมขึ้นปี พ.ศ. 2570 (ไม่กระทบเลขปี 2569)
-- ==============================================================================

-- 1. ล็อกความปลอดภัย public.district_doc_queue
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_tables WHERE schemaname = 'public' AND tablename = 'district_doc_queue') THEN
    ALTER TABLE public.district_doc_queue ENABLE ROW LEVEL SECURITY;

    REVOKE ALL ON TABLE public.district_doc_queue FROM anon;
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE public.district_doc_queue TO authenticated, service_role;

    DROP POLICY IF EXISTS "Allow authenticated manage district_doc_queue" ON public.district_doc_queue;
    CREATE POLICY "Allow authenticated manage district_doc_queue"
      ON public.district_doc_queue
      FOR ALL
      TO authenticated
      USING (auth.uid() IS NOT NULL)
      WITH CHECK (auth.uid() IS NOT NULL);
  END IF;
END $$;

-- 2. Auto-Guard: เปิด RLS ให้ทุกตารางใน schema public ที่อาจยังไม่ได้เปิด (แก้ rls_disabled_in_public 100%)
DO $$
DECLARE
  r RECORD;
  pol_count INT;
BEGIN
  FOR r IN (
    SELECT tablename
    FROM pg_tables
    WHERE schemaname = 'public'
      AND rowsecurity = false
  ) LOOP
    EXECUTE format('ALTER TABLE public.%I ENABLE ROW LEVEL SECURITY;', r.tablename);
    RAISE NOTICE 'Enabled RLS on public.%', r.tablename;

    SELECT COUNT(*) INTO pol_count
    FROM pg_policies
    WHERE schemaname = 'public' AND tablename = r.tablename;

    IF pol_count = 0 THEN
      EXECUTE format(
        'CREATE POLICY "Allow authenticated access" ON public.%I FOR ALL TO authenticated USING (auth.uid() IS NOT NULL) WITH CHECK (auth.uid() IS NOT NULL);',
        r.tablename
      );
      EXECUTE format(
        'GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE public.%I TO authenticated, service_role;',
        r.tablename
      );
      RAISE NOTICE 'Created default authenticated policy on public.%', r.tablename;
    END IF;
  END LOOP;
END $$;

-- 3. เตรียมขึ้นปี พ.ศ. 2570: รีเซ็ตเลขเริ่มต้นของระบบสารบรรณเป็น 1
--    (ไม่กระทบเลขปี 2569 ที่รันเลยค่าเริ่มต้นไปแล้ว และทำให้วันที่ 4 ม.ค. 2570 ทุกหมวดเริ่มนับ 1)
UPDATE public.settings
SET
  start_incoming_seq = 1,
  start_outgoing_seq = 1,
  start_memo_seq = 1,
  start_order_seq = 1
WHERE
  COALESCE(start_incoming_seq, 1) <> 1
  OR COALESCE(start_outgoing_seq, 1) <> 1
  OR COALESCE(start_memo_seq, 1) <> 1
  OR COALESCE(start_order_seq, 1) <> 1;

-- 4. ตรวจสอบผลลัพธ์หลังรัน
SELECT tablename, rowsecurity
FROM pg_tables
WHERE schemaname = 'public' AND rowsecurity = false;

SELECT start_incoming_seq, start_outgoing_seq, start_memo_seq, start_order_seq
FROM public.settings
LIMIT 1;

NOTIFY pgrst, 'reload schema';
