import { parse } from "../shared/board";
import type { ResearchStep } from "../types";

export const capital = (text: string) =>
  text.charAt(0).toUpperCase() + text.slice(1);

export const day = (value: string | null | undefined) => {
  const at = parse(value);
  return at
    ? new Date(at).toLocaleDateString("en-GB", {
        day: "numeric",
        month: "short",
      })
    : "";
};

export const clock = (value: string) =>
  new Date(parse(value)).toLocaleTimeString("en-GB", {
    hour: "2-digit",
    minute: "2-digit",
  });

const TOOL: Record<ResearchStep["tool"], string> = {
  http: "Request",
  code: "Read",
  exec: "Command",
  browser: "Page",
  poc: "PoC",
  file: "File",
};

export function Step({ step }: { step: ResearchStep }) {
  const target = step.target ?? "";
  const searched = step.tool === "code" && step.method === "search";
  return (
    <>
      {searched ? "Searched" : TOOL[step.tool]}{" "}
      <code>
        {step.tool === "http" && `${step.method} `}
        {step.tool === "code" && !searched ? target.split("/").pop() : target}
      </code>
      {step.status ? ` ${step.status}` : ""}
    </>
  );
}
