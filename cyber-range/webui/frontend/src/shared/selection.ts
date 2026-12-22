// RE-10: the hypothesis the operator is working on. It stays selected from tool
// to tool and across a reload, one per campaign (or per arena without one).
import { useEffect, useState } from "react";

const CHANGED = "nv:hypothesis";
const key = (scope: string) => `nidavellir-hypothesis:${scope}`;

export function selectedHypothesis(scope: string): string {
  try {
    return sessionStorage.getItem(key(scope)) || "";
  } catch {
    return "";
  }
}

export function selectHypothesis(scope: string, id: string) {
  try {
    if (id) sessionStorage.setItem(key(scope), id);
    else sessionStorage.removeItem(key(scope));
  } catch {
    /* storage may be unavailable */
  }
  window.dispatchEvent(new Event(CHANGED));
}

export function useSelectedHypothesis(scope: string) {
  const [value, setValue] = useState(() => selectedHypothesis(scope));
  useEffect(() => {
    const read = () => setValue(selectedHypothesis(scope));
    read();
    window.addEventListener(CHANGED, read);
    return () => window.removeEventListener(CHANGED, read);
  }, [scope]);
  return [value, (id: string) => selectHypothesis(scope, id)] as const;
}
