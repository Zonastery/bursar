import React from "react";
import definitions from "../../diagrams/definitions.json";
import styles from "./Diagram.module.css";

type DiagramName =
  "overview" | "catalog" | "accounting" | "lease" | "usage" | "subscriptions";
type Node = { id: string; label: string; kind: string };
type Edge = {
  from: string;
  to: string;
  label?: string;
  startArrowhead?: string;
};
const layouts: Record<
  DiagramName,
  { caption: string; rows: string[][]; linear?: boolean }
> = {
  overview: {
    caption: "Bursar architecture",
    rows: [["app"], ["sdk"], ["db", "provider"]],
  },
  catalog: {
    caption: "Configuration revisions",
    rows: [["config"], ["publish"], ["activate"], ["latest", "pinned"]],
  },
  accounting: {
    caption: "Usage accounting",
    rows: [
      ["operation"],
      ["allowance"],
      ["remaining"],
      ["ledger", "covered"],
      ["receipt"],
    ],
  },
  lease: {
    caption: "Lease lifecycle",
    rows: [["reserve"], ["work"], ["settle", "release"]],
  },
  usage: {
    caption: "Usage pricing example",
    rows: [["measure"], ["rate"], ["price"], ["receipt"]],
    linear: true,
  },
  subscriptions: {
    caption: "Subscription webhook lifecycle",
    rows: [["provider"], ["app"], ["adapter"], ["bursar"], ["db"]],
    linear: true,
  },
};

export default function Diagram({ name }: { name: DiagramName }) {
  const layout = layouts[name];
  const source =
    definitions.diagrams[
      name === "subscriptions" ? "subscriptions-mobile" : name
    ];
  const nodes: Node[] = source.nodes;
  const edges: Edge[] = source.edges;
  return (
    <figure className={styles.figure} aria-label={layout.caption}>
      <figcaption className={styles.caption}>{layout.caption}</figcaption>
      <div className={`${styles.flow} ${layout.linear ? styles.linear : ""}`}>
        {layout.rows.map((row, index) => {
          const previous = layout.rows[index - 1];
          const links = previous
            ? edges.filter(
                (edge) => previous.includes(edge.from) && row.includes(edge.to),
              )
            : [];
          return (
            <React.Fragment key={row.join()}>
              {previous && (
                <div
                  className={`${styles.connection} ${links.some((edge) => edge.label === "×") ? styles.multiply : ""}`}
                  aria-hidden="true"
                >
                  <svg
                    className={styles.lines}
                    viewBox="0 0 100 40"
                    preserveAspectRatio="none"
                  >
                    {links.map((edge) => {
                      const x1 =
                        ((previous.indexOf(edge.from) + 0.5) * 100) /
                        previous.length;
                      const x2 =
                        ((row.indexOf(edge.to) + 0.5) * 100) / row.length;
                      return (
                        <path
                          key={`${edge.from}-${edge.to}`}
                          d={`M ${x1} 0 L ${x1} 20 L ${x2} 20 L ${x2} 38`}
                        />
                      );
                    })}
                  </svg>
                  {links
                    .filter((edge) => edge.label !== "×")
                    .map((edge) => (
                      <React.Fragment key={`arrows-${edge.from}-${edge.to}`}>
                        <span
                          className={styles.arrowEnd}
                          style={
                            {
                              "--edge-x": `${((row.indexOf(edge.to) + 0.5) * 100) / row.length}%`,
                            } as React.CSSProperties
                          }
                        />
                        {edge.startArrowhead && (
                          <span
                            className={styles.arrowStart}
                            style={
                              {
                                "--edge-x": `${((previous.indexOf(edge.from) + 0.5) * 100) / previous.length}%`,
                              } as React.CSSProperties
                            }
                          />
                        )}
                      </React.Fragment>
                    ))}
                  {links
                    .filter((edge) => edge.label)
                    .map((edge) => (
                      <span
                        className={styles.edgeLabel}
                        key={edge.to}
                        style={
                          {
                            "--edge-x": `${((row.indexOf(edge.to) + 0.5) * 100) / row.length}%`,
                          } as React.CSSProperties
                        }
                      >
                        {edge.label}
                      </span>
                    ))}
                </div>
              )}
              <div
                className={`${styles.row} ${row.length === 1 ? styles.single : ""}`}
              >
                {row.map((id) => {
                  const node = nodes.find((item) => item.id === id)!;
                  const [title, ...details] = node.label.split("\n");
                  return (
                    <div
                      key={id}
                      className={`${styles.node} ${styles[node.kind] || ""}`}
                    >
                      {links
                        .filter((edge) => edge.to === id && edge.label)
                        .map((edge) => (
                          <span className={styles.srOnly} key={edge.from}>
                            {edge.label}:{" "}
                          </span>
                        ))}
                      <strong>{title}</strong>
                      {details.length > 0 && <span>{details.join(" ")}</span>}
                    </div>
                  );
                })}
              </div>
            </React.Fragment>
          );
        })}
      </div>
    </figure>
  );
}
