-- Migration: Create email_verifications table for custom OTP verification flow
CREATE TABLE IF NOT EXISTS public.email_verifications (
    email TEXT PRIMARY KEY,
    otp_hash TEXT NOT NULL,
    expires_at TIMESTAMPTZ NOT NULL,
    attempts INTEGER DEFAULT 0 NOT NULL,
    resend_count INTEGER DEFAULT 1 NOT NULL,
    verified BOOLEAN DEFAULT FALSE NOT NULL,
    created_at TIMESTAMPTZ DEFAULT NOW() NOT NULL,
    updated_at TIMESTAMPTZ DEFAULT NOW() NOT NULL
);

-- Enable Row Level Security (RLS) to prevent public client-side access
ALTER TABLE public.email_verifications ENABLE ROW LEVEL SECURITY;
