import type { ReactNode } from "react";
import Link from "@docusaurus/Link";
import Layout from "@theme/Layout";
import Heading from "@theme/Heading";
import Tabs from "@theme/Tabs";
import TabItem from "@theme/TabItem";
import CodeBlock from "@theme/CodeBlock";
import styles from "./index.module.css";

const languages = [
  {
    id: "python",
    name: "Python",
    version: "Python 3.12–3.15",
    command: 'pip install "bursar[postgres]"',
    api: "/docs/python-api",
  },
  {
    id: "ts",
    name: "TypeScript",
    version: "Node.js 22+",
    command: "npm install @zonastery/bursar pg",
    api: "/docs/javascript-api",
  },
  {
    id: "go",
    name: "Go",
    version: "Go 1.27.4+",
    command: "go get github.com/Zonastery/bursar/golang/v3",
    api: "/docs/go-api",
  },
];

function LedgerIllustration() {
  return (
    <svg
      className={styles.illustration}
      viewBox="0 0 520 340"
      fill="none"
      aria-hidden="true"
    >
      <defs>
        <pattern
          id="home-dots"
          width="16"
          height="16"
          patternUnits="userSpaceOnUse"
        >
          <circle cx="1" cy="1" r="1" fill="currentColor" opacity=".18" />
        </pattern>
        <radialGradient id="home-fade">
          <stop stopColor="white" />
          <stop offset="1" stopColor="white" stopOpacity="0" />
        </radialGradient>
        <mask id="home-mask">
          <rect width="520" height="340" fill="url(#home-fade)" />
        </mask>
      </defs>
      <rect
        width="520"
        height="340"
        fill="url(#home-dots)"
        mask="url(#home-mask)"
      />
      <g stroke="currentColor" strokeWidth="1.2" strokeLinejoin="round">
        <g opacity=".35" strokeDasharray="3 6">
          <path d="M112 106v112M256 39v221M408 105v113" />
          <path d="M112 218l144 72 152-72" />
        </g>
        <path
          className={styles.layerSide}
          d="M112 222l144 72 152-72v-15l-152 72-144-72z"
        />
        <path className={styles.layerBase} d="M112 207l144-71 152 71-152 72z" />
        <path d="M143 207l113-55 121 55-121 57z" opacity=".55" />
        <path
          d="M174 207l82-40 90 40-90 42zM205 207l51-25 58 25-58 27z"
          opacity=".35"
        />
        <path
          className={styles.layerSide}
          d="M130 172l126 63 134-63v-14l-134 63-126-63z"
        />
        <path
          className={styles.layerMiddle}
          d="M130 158l126-62 134 62-134 63z"
        />
        <path d="M155 158l101-49 109 49-109 51z" opacity=".5" />
        <path
          d="M177 158l28-14 35 17-28 14zM222 136l48 23M232 131l48 23M245 175l65-31M255 180l65-31M265 185l65-31"
          opacity=".65"
        />
        <path
          className={styles.layerSide}
          d="M147 111l109 54 117-54V98l-117 54-109-54z"
        />
        <path className={styles.layerTop} d="M147 98l109-53 117 53-117 54z" />
        <path d="M170 98l86-42 94 42-94 43z" opacity=".55" />
        <path
          d="M192 94l29-14M201 99l29-14M210 104l29-14M219 109l29-14M254 72l67 31M243 77l67 31M232 82l67 31"
          opacity=".6"
        />
        <path d="M282 117l29-14 14 7-29 14z" fill="#d9a94e" stroke="#bd8832" />
        <circle cx="112" cy="106" r="3" fill="var(--bursar-accent)" />
        <circle cx="408" cy="105" r="3" fill="var(--bursar-accent)" />
      </g>
    </svg>
  );
}

export default function Home(): ReactNode {
  return (
    <Layout
      title="Documentation"
      description="PostgreSQL-native credits and usage billing for Python, TypeScript, and Go."
    >
      <main className={styles.main}>
        <header className={styles.hero}>
          <div className={styles.wrap + " " + styles.heroGrid}>
            <div className={styles.heroCopy}>
              <p className={styles.eyebrow}>
                Open-source billing infrastructure
              </p>
              <Heading as="h1">Bursar documentation</Heading>
              <p className={styles.lead}>
                Bursar meters usage and manages credits, pricing, and
                entitlements in PostgreSQL. Your payment provider handles
                checkout, subscriptions, and invoices.
              </p>
              <div className={styles.actions}>
                <Link className={styles.primary} to="/docs/quickstart">
                  Quickstart <span aria-hidden="true">→</span>
                </Link>
                <Link
                  className={styles.secondary}
                  to="/docs/concepts/architecture"
                >
                  Architecture <span aria-hidden="true">→</span>
                </Link>
              </div>
              <p className={styles.meta}>
                PostgreSQL 16 &amp; 17 <span>/</span> AGPL-3.0-only
              </p>
            </div>
            <LedgerIllustration />
          </div>
        </header>
        <section className={styles.install} aria-labelledby="install-heading">
          <div className={styles.wrap + " " + styles.installGrid}>
            <div>
              <Heading as="h2" id="install-heading">
                Install the SDK
              </Heading>
              <p className={styles.description}>
                Install the Python, TypeScript, or Go SDK and explore its API.
              </p>
            </div>
            <div className={styles.installPanel}>
              <Tabs groupId="lang">
                {languages.map((language) => (
                  <TabItem
                    key={language.id}
                    value={language.id}
                    label={language.name}
                  >
                    <div className={styles.command}>
                      <CodeBlock language="bash">{language.command}</CodeBlock>
                    </div>
                    <div className={styles.installFooter}>
                      <span>{language.version}</span>
                      <Link to={language.api}>
                        {language.name} API reference{" "}
                        <span aria-hidden="true">→</span>
                      </Link>
                    </div>
                  </TabItem>
                ))}
              </Tabs>
            </div>
          </div>
        </section>
        <section
          className={styles.resources}
          aria-labelledby="resources-heading"
        >
          <div className={styles.wrap}>
            <div className={styles.sectionHeading}>
              <div>
                <Heading as="h2" id="resources-heading">
                  Explore Bursar
                </Heading>
              </div>
            </div>
            <div className={styles.resourceGrid}>
              <div className={styles.resource}>
                <Link className={styles.resourceTitle} to="/docs/concepts">
                  Concepts <span aria-hidden="true">→</span>
                </Link>
                <p>Learn about pricing rules, plans, and the ledger.</p>
                <div className={styles.topicLinks}>
                  <Link to="/docs/concepts/architecture">Architecture</Link>
                  <Link to="/docs/concepts/pricing">Pricing</Link>
                  <Link to="/docs/concepts/data-model">Data model</Link>
                </div>
              </div>
              <div className={styles.resource}>
                <Link className={styles.resourceTitle} to="/docs/guides">
                  Guides <span aria-hidden="true">→</span>
                </Link>
                <p>Set up tenants, credits, and webhooks.</p>
                <div className={styles.topicLinks}>
                  <Link to="/docs/guides/credit-lifecycle">
                    Credit lifecycle
                  </Link>
                  <Link to="/docs/guides/multitenancy">Multitenancy</Link>
                  <Link to="/docs/guides/subscription-integration">
                    Subscriptions
                  </Link>
                </div>
              </div>
              <div className={styles.resource}>
                <Link className={styles.resourceTitle} to="/docs/tutorials">
                  Tutorials <span aria-hidden="true">→</span>
                </Link>
                <p>Work through executable Python notebooks.</p>
                <div className={styles.topicLinks}>
                  <Link to="/docs/notebooks/first_pricing_config">
                    First pricing configuration
                  </Link>
                  <Link to="/docs/notebooks/credit_lifecycle">
                    Credit lifecycle
                  </Link>
                </div>
              </div>
              <div className={styles.resource}>
                <Link className={styles.resourceTitle} to="/docs/reference">
                  Tools &amp; reference <span aria-hidden="true">→</span>
                </Link>
                <p>Find CLI commands and database tables.</p>
                <div className={styles.topicLinks}>
                  <Link to="/docs/cli">CLI</Link>
                  <Link to="/docs/agent-skills">Agent skill</Link>
                  <Link to="/docs/concepts/database-schema">
                    Database schema
                  </Link>
                </div>
              </div>
            </div>
          </div>
        </section>
      </main>
    </Layout>
  );
}
