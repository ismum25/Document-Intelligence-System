import { STATUS_LABEL, STATUS_TONE } from "@/lib/labels";

export function StatusLabel({ status, text }: { status: string; text?: string }) {
  return (
    <span className="status" data-tone={STATUS_TONE[status] ?? "idle"}>
      {text ?? STATUS_LABEL[status] ?? status}
    </span>
  );
}
