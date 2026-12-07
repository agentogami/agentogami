import { useSyncExternalStore } from "react";
import {
  getApiAuthRevision,
  subscribeApiAuthRevision,
} from "../api/client";

export function useApiAuthRevision(): number {
  return useSyncExternalStore(
    subscribeApiAuthRevision,
    getApiAuthRevision,
    getApiAuthRevision,
  );
}
