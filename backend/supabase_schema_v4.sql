-- Apply once before deploying the new backend. Existing rows remain intact.
BEGIN;
CREATE TABLE IF NOT EXISTS public.chat_requests (
    user_id uuid NOT NULL REFERENCES auth.users(id) ON DELETE CASCADE,
    request_id uuid NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (user_id, request_id)
);
ALTER TABLE public.chat_requests ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.chat_requests FROM PUBLIC, anon, authenticated;
GRANT SELECT, INSERT, DELETE ON public.chat_requests TO service_role;
-- File paths and ownership are server-managed. Keep the existing RLS read policies.
REVOKE INSERT, UPDATE, DELETE ON public.documents, public.conversations FROM PUBLIC, anon, authenticated;
COMMIT;
