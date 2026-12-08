import { Select } from "@cloudflare/kumo/components/select";
import type { ReactNode } from "react";

// MARK: - Filter

/** Kumo needs a value for "everything"; the page uses an empty one. */
const ALL = "__all__";

export function FilterSelect({ label, info, value, options, optionLabel, onChange }: {
  label: string;
  info: ReactNode;
  value: string;
  options: string[];
  optionLabel: (option: string) => string;
  onChange: (value: string) => void;
}) {
  // A value from the address that no call has any more stays visible, so it can be cleared.
  const values = [...new Set([...options, ...(value ? [value] : [])])];
  const items = [{ label: "All", value: ALL }, ...values.map((option) => ({ label: optionLabel(option), value: option }))];
  return (
    <div className="filter">
      <span className="filter-label">{label}{info}</span>
      <Select
        aria-label={label}
        size="sm"
        className="filter-select"
        items={items}
        value={value || ALL}
        onValueChange={(next) => onChange(next === ALL || !next ? "" : next)}
      />
    </div>
  );
}
