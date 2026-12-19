import type { ReactNode } from "react";
import Link from "@docusaurus/Link";
import type { Props } from "@theme/DocCard/Layout";

export default function DocCardLayout({
  href,
  title,
  description,
  className,
}: Props): ReactNode {
  return (
    <Link
      href={href}
      className={["bursar-doc-card", className].filter(Boolean).join(" ")}
    >
      <h2 className="bursar-doc-card__title">
        {title}
        <span className="bursar-doc-card__arrow" aria-hidden="true" />
      </h2>
      {description && (
        <p className="bursar-doc-card__description">{description}</p>
      )}
    </Link>
  );
}
