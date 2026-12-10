"use client";

import { useQuery } from "@tanstack/react-query";
import { createContext, type ReactNode, use } from "react";
import { api, type Me, setCsrfToken, unwrap } from "@/lib/api/client";

const SessionContext = createContext<Me | null>(null);

export async function fetchMe(): Promise<Me> {
  const me = await unwrap(api.GET("/api/v1/auth/me"));
  setCsrfToken(me.csrf_token);
  return me;
}

/** Loads /auth/me once; children render only for a signed-in user (401 goes to /login). */
export function SessionProvider({
  children,
  fallback,
}: {
  children: ReactNode;
  fallback: ReactNode;
}) {
  const { data } = useQuery({
    queryKey: ["me"],
    queryFn: fetchMe,
    staleTime: Infinity,
    retry: false,
  });
  return data ? <SessionContext value={data}>{children}</SessionContext> : fallback;
}

export function useSession(): Me {
  const me = use(SessionContext);
  if (!me) throw new Error("useSession outside SessionProvider");
  return me;
}
