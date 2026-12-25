import { supabase } from './supabase';

/**
 * Wrapper around fetch() that attaches the active Supabase access token
 * as `Authorization: Bearer <token>` instead of an untrusted X-User-Id header.
 */
export async function authFetch(input: string, init: RequestInit = {}): Promise<Response> {
  const headers = new Headers(init.headers || {});
  if (supabase) {
    const { data: { session } } = await supabase.auth.getSession();
    if (session?.access_token) {
      headers.set('Authorization', `Bearer ${session.access_token}`);
    }
  }
  return fetch(input, { ...init, headers });
}
