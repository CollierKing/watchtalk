import { useSearchParams } from "react-router";

// MARK: - More detail

/** Whether the tables show every column; kept in the address like the filters. */
export function useDetail(): [boolean, (on: boolean) => void] {
  const [params, setParams] = useSearchParams();
  const set = (on: boolean) =>
    setParams((current) => {
      const next = new URLSearchParams(current);
      if (on) next.set("detail", "1");
      else next.delete("detail");
      return next;
    }, { replace: true, preventScrollReset: true });
  return [params.get("detail") === "1", set];
}
