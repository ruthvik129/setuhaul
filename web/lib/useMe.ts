"use client";

import { useEffect, useState } from "react";
import { useRouter } from "next/navigation";
import { api, ApiError } from "./api";
import type { Me, Role } from "./types";

/** Resolves the signed-in account from the server. Wrong role or no session sends the user to the right page. */
export function useMe(expected: Role) {
  const router = useRouter();
  const [me, setMe] = useState<Me | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let live = true;
    api.me().then(
      (m) => {
        if (!live) return;
        if (m.role !== expected) router.replace(m.role === "driver" ? "/driver" : "/coordinator");
        else setMe(m);
      },
      (e: unknown) => {
        if (!live) return;
        if (e instanceof ApiError && e.status === 401) router.replace("/");
        else setError(e instanceof Error ? e.message : "Can't reach SetuHaul.");
      },
    );
    return () => { live = false; };
  }, [expected, router]);

  return { me, error };
}
