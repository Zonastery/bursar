import type { ReactNode } from "react";
import Link from "@docusaurus/Link";
import useBaseUrl from "@docusaurus/useBaseUrl";
import Layout from "@theme/Layout";
import Heading from "@theme/Heading";
import Tabs from "@theme/Tabs";
import TabItem from "@theme/TabItem";
import CodeBlock from "@theme/CodeBlock";
import styles from "./index.module.css";

const paths = [
  {
    number: "01",
    title: "Quickstart",
    description:
      "Install Bursar, configure pricing, and record a first charge.",
    to: "/docs/quickstart",
  },
  {
    number: "02",
    title: "Tutorials",
    description:
      "Explore the system through executable, step-by-step examples.",
    to: "/docs/tutorials",
  },
  {
    number: "03",
    title: "Guides",
    description:
      "Implement tenancy, credit controls, subscriptions, and observability.",
    to: "/docs/guides",
  },
  {
    number: "04",
    title: "Concepts",
    description: "Understand the ledger, pricing, plans, and billing model.",
    to: "/docs/concepts",
  },
];

export default function Home(): ReactNode {
  const diagram = useBaseUrl("/img/diagrams/overview.png");
  return (
    <Layout
      title="Credits and usage billing"
      description="PostgreSQL-native credits and usage billing for applications, with Python, TypeScript, and Go SDKs."
    >
      <main>
        <header className={styles.hero}>
          <div className={`container ${styles.heroInner}`}>
            <div>
              <p className={styles.eyebrow}>
                Open-source billing infrastructure
              </p>
              <Heading as="h1">Bursar</Heading>
              <p className={styles.lead}>
                Credits and usage billing in your PostgreSQL database. Integrate
                metering, prepaid credits, plans, and subscriptions with Python,
                TypeScript, or Go.
              </p>
              <div className={styles.actions}>
                <Link className="button button--primary" to="/docs/quickstart">
                  Get started →
                </Link>
                <Link
                  className="button button--outline button--secondary"
                  to="/docs/intro"
                >
                  Introduction →
                </Link>
              </div>
              <p className={styles.meta}>
                PostgreSQL 16 and 17 <span> / </span> AGPL-3.0-only
              </p>
            </div>
            <div className={styles.example}>
              <div className={styles.exampleTitle}>Record a metered charge</div>
              <Tabs groupId="lang">
                <TabItem value="python" label="Python">
                  <CodeBlock language="python">{`key = "request:0195"
usage = UsageMetrics(
    operation="export_report",
)
charge = bursar.credits.deduct(
    account_id,
    usage,
    idempotency_key=key,
)`}</CodeBlock>
                </TabItem>
                <TabItem value="ts" label="TypeScript">
                  <CodeBlock language="typescript">{`const key = "request:0195";
const usage = { operation: "export_report" };
const charge = await bursar.credits.deduct(
  accountId,
  usage,
  { idempotencyKey: key },
);`}</CodeBlock>
                </TabItem>
                <TabItem value="go" label="Go">
                  <CodeBlock language="go">{`key := "request:0195"
usage := bursar.UsageMetrics{
  Operation: "export_report",
}
options := bursar.PricedUsageOptions{
  IdempotencyKey: key,
}
charge, err := sdk.Credits.DeductUsage(
  ctx, accountID, usage, options,
)`}</CodeBlock>
                </TabItem>
              </Tabs>
              <p>
                See the <Link to="/docs/quickstart">quickstart</Link> for setup
                and complete examples.
              </p>
            </div>
          </div>
        </header>
        <section className={styles.section} aria-labelledby="start-heading">
          <div className={`container ${styles.sectionLayout}`}>
            <div>
              <p className={styles.eyebrow}>Documentation</p>
              <Heading as="h2" id="start-heading">
                From first charge to production
              </Heading>
              <p className={styles.intro}>
                Choose a starting point based on what you need to accomplish.
              </p>
            </div>
            <div className={styles.pathList}>
              {paths.map((path) => (
                <Link className={styles.path} key={path.number} to={path.to}>
                  <span className={styles.number}>{path.number}</span>
                  <span>
                    <strong>{path.title}</strong>
                    <span className={styles.pathDescription}>
                      {path.description}
                    </span>
                  </span>
                  <span className={styles.arrow} aria-hidden="true">
                    →
                  </span>
                </Link>
              ))}
            </div>
          </div>
        </section>
        <section
          className={`${styles.section} ${styles.architecture}`}
          aria-labelledby="architecture-heading"
        >
          <div className={`container ${styles.sectionLayout}`}>
            <div>
              <p className={styles.eyebrow}>Architecture</p>
              <Heading as="h2" id="architecture-heading">
                Credits and usage in PostgreSQL
              </Heading>
              <p className={styles.intro}>
                Bursar stores credits and usage in your PostgreSQL database.
                Optional payment providers handle checkout and subscription
                events, which Bursar uses to update billing state and credits.
              </p>
              <Link
                className={styles.textLink}
                to="/docs/concepts/architecture"
              >
                Explore the architecture →
              </Link>
            </div>
            <figure className={styles.figure}>
              <img
                src={diagram}
                alt="Overview of the Bursar application and PostgreSQL boundary"
              />
              <figcaption>
                Application, Bursar, and storage boundaries
              </figcaption>
            </figure>
          </div>
        </section>
        <section className={styles.section} aria-labelledby="reference-heading">
          <div className={`container ${styles.sectionLayout}`}>
            <div>
              <p className={styles.eyebrow}>SDK reference</p>
              <Heading as="h2" id="reference-heading">
                Work in your language
              </Heading>
              <p className={styles.intro}>
                Find installation instructions and API details for each
                supported SDK.
              </p>
            </div>
            <div className={styles.sdkList}>
              <Link to="/docs/python-api">
                <strong>Python</strong>
                <span>SDK and API reference →</span>
              </Link>
              <Link to="/docs/javascript-api">
                <strong>TypeScript</strong>
                <span>SDK and API reference →</span>
              </Link>
              <Link to="/docs/go-api">
                <strong>Go</strong>
                <span>SDK and API reference →</span>
              </Link>
            </div>
          </div>
        </section>
      </main>
    </Layout>
  );
}
