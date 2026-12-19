import React, { useCallback, useEffect, useRef, useState } from "react";

/** Adds navigation after Docusaurus has rendered the Mermaid SVG. */
export default function SchemaErd({ children }: { children: React.ReactNode }) {
  const viewport = useRef<HTMLDivElement>(null);
  const [tables, setTables] = useState<string[]>([]);
  const [diagram, setDiagram] = useState<SVGSVGElement | null>(null);
  const [selected, setSelected] = useState("credit_accounts");

  const navigate = useCallback((name: string) => {
    const container = viewport.current;
    if (!container) return;
    const nodes = container.querySelectorAll<SVGGElement>(
      "svg.erDiagram g.node[id]",
    );
    const node = Array.from(nodes).find(
      (element) => element.id.match(/-entity-(.+)-\d+$/)?.[1] === name,
    );
    if (!node || !container.getClientRects().length) return;
    const bounds = container.getBoundingClientRect();
    const target = node.getBoundingClientRect();
    container.scrollTo({
      left: container.scrollLeft + target.left - bounds.left - 16,
      top: container.scrollTop + target.top - bounds.top - 16,
    });
  }, []);

  useEffect(() => {
    const container = viewport.current;
    if (!container) return;
    const initialize = () => {
      const svg = container.querySelector<SVGSVGElement>("svg.erDiagram");
      if (!svg || !svg.viewBox.baseVal.width) return;
      const viewBox = svg.viewBox.baseVal;
      svg.style.width = `${viewBox.width}px`;
      svg.style.height = `${viewBox.height}px`;
      svg.style.maxWidth = "none";
      const names = Array.from(svg.querySelectorAll<SVGGElement>("g.node[id]"))
        .map((node) => node.id.match(/-entity-(.+)-\d+$/)?.[1])
        .filter((name): name is string => Boolean(name))
        .sort();
      setDiagram(svg);
      setTables((previous) =>
        previous.join("\0") === names.join("\0") ? previous : names,
      );
    };
    const observer = new MutationObserver(initialize);
    observer.observe(container, { childList: true, subtree: true });
    initialize();
    return () => observer.disconnect();
  }, []);

  useEffect(() => {
    const details = viewport.current?.closest("details");
    const showSelection = () => {
      if (details?.open) requestAnimationFrame(() => navigate(selected));
    };
    details?.addEventListener("toggle", showSelection);
    showSelection();
    return () => details?.removeEventListener("toggle", showSelection);
  }, [diagram, navigate, selected, tables]);

  return (
    <>
      <label>
        Find a table{" "}
        <select
          value={selected}
          disabled={!tables.length}
          onChange={(event) => setSelected(event.target.value)}
        >
          {!tables.length && <option value={selected}>Loading diagram…</option>}
          {tables.map((name) => (
            <option key={name} value={name}>
              {name}
            </option>
          ))}
        </select>
      </label>
      <div
        ref={viewport}
        className="schema-erd-viewport"
        tabIndex={0}
        role="region"
        aria-label="Schema diagram, scrollable in both directions"
      >
        {children}
      </div>
    </>
  );
}
