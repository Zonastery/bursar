import { execFileSync, spawnSync } from "node:child_process";
import { mkdtempSync, readFileSync, readdirSync, rmSync, writeFileSync } from "node:fs";
import { join, resolve } from "node:path";
import { pathToFileURL } from "node:url";
import { afterAll, beforeAll, describe, expect, it } from "vitest";
const root = resolve(import.meta.dirname, "..");
let temporary: string;
let cli: string;
const run = (...args: string[]) =>
  spawnSync(process.execPath, [cli, ...args], {
    cwd: temporary,
    encoding: "utf8",
  });

describe("npm package config executable", () => {
  beforeAll(() => {
    execFileSync("bun", ["run", "build"], { cwd: root, stdio: "pipe" });
    temporary = mkdtempSync(join(root, ".cli-test-"));
    execFileSync(
      "npm",
      [
        "pack",
        "--ignore-scripts",
        "--cache",
        join(temporary, "cache"),
        "--pack-destination",
        temporary,
      ],
      {
        cwd: root,
        stdio: "pipe",
      },
    );
    const tarball = readdirSync(temporary).find((file) => file.endsWith(".tgz"));
    if (!tarball) throw new Error("npm pack did not create a package tarball");
    execFileSync("tar", ["-xzf", join(temporary, tarball), "-C", temporary]);
    cli = join(temporary, "package", "dist", "cli.js");
  }, 60_000);
  afterAll(() => rmSync(temporary, { recursive: true, force: true }));

  it("ships the exact starter and schema and quotes it offline", () => {
    expect(
      readFileSync(
        join(temporary, "package", "dist", "generated", "pricing-config.schema.json"),
        "utf8",
      ),
    ).toContain('"version"');
    expect(run("init").status).toBe(0);
    const starter = readFileSync(join(temporary, "bursar.yaml"), "utf8");
    expect(starter).toBe(readFileSync(resolve(root, "../python/src/bursar/starter.yaml"), "utf8"));
    expect(starter).toContain("on_signup: 20");
    expect(JSON.parse(run("validate", "bursar.yaml").stdout)).toEqual({
      valid: true,
      errors: [],
    });
    const quote = JSON.parse(run("quote", "bursar.yaml", "--operation", "export_report").stdout);
    expect(quote.total).toBe("2.000000");
    expect(Object.keys(quote).sort()).toEqual(["breakdown", "total"]);
    expect(run("init").status).toBe(1);
    expect(readFileSync(join(temporary, "bursar.yaml"), "utf8")).toBe(starter);
  });

  it("generates a standalone public contract from the packaged CLI", () => {
    writeFileSync(
      join(temporary, "features.yaml"),
      `version: 1
pricing:
  operations:
    export_job: { charge: 12, expose: download }
    accounting: { charge: 1 }
`,
    );
    const result = run("generate-types", "features.yaml");
    expect(result.status).toBe(0);
    expect(result.stdout).toContain("download: operationAccess");
    expect(result.stdout).not.toContain("accounting");
    expect(result.stdout).not.toContain("export_job");
    expect(result.stdout).toContain("CapacityCounterKey = never");
  });

  it("selects the typed account cache through the packaged React hooks", () => {
    execFileSync(
      process.execPath,
      [
        "--input-type=module",
        "-e",
        `
      import { createElement } from "react";
      import { renderToStaticMarkup } from "react-dom/server";
      import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
      import { createEntitlementHooks } from "@zonastery/bursar/react";
      const alice = {
        plan: "free", credits: { available: "10" }, features: { chat: { allowed: true, reason: null } }
      };
      // Host applications can enable placeholder data globally. Never show it as access.
      const client = new QueryClient({ defaultOptions: { queries: { placeholderData: alice } } });
      const hooks = createEntitlementHooks({ queryFn: async () => { throw new Error("unexpected fetch"); } });
      client.setQueryData([...hooks.queryKey, "alice"], alice);
      function Account({ subject }) {
        const snapshot = hooks.useEntitlements({ subject });
        const chat = hooks.useEntitlement("chat", { subject });
        return snapshot.data?.plan + "/" + chat.data?.allowed;
      }
      const render = subject => renderToStaticMarkup(createElement(QueryClientProvider, { client },
        createElement(Account, { subject })));
      if (render("alice") !== "free/true" || render("bob") !== "undefined/undefined" ||
          render(null) !== "undefined/undefined")
        throw new Error("Unexpected entitlement selection");
    `,
      ],
      { cwd: join(temporary, "package"), stdio: "pipe" },
    );
  });

  it("reports errors as JSON and rejects unknown options", () => {
    writeFileSync(join(temporary, "invalid.yaml"), "version: 1\ninvalid: true\n");
    const invalid = run("validate", "invalid.yaml");
    expect(invalid.status).toBe(1);
    expect(JSON.parse(invalid.stderr).error.code).toBe("CONFIG_ERROR");
    const unknown = run("quote", "invalid.yaml", "--unknown");
    expect(unknown.status).toBe(1);
    expect(JSON.parse(unknown.stderr).error.message).toContain("--unknown");
    expect(run("--help").stdout).toContain("bursar-config");
  });

  it("loads the packaged Paddle subpath with the optional official SDK", () => {
    execFileSync(
      process.execPath,
      [
        "--input-type=module",
        "-e",
        `
      import { PaddleProvider } from "@zonastery/bursar/providers/paddle";
      import { Paddle, Environment } from "@paddle/paddle-node-sdk";
      const client = new Paddle("test", { environment: Environment.sandbox });
      const provider = new PaddleProvider({
        getClient: () => client, webhookSecret: "test", eventSink: { ingestBillingEvent: async () => ({handled: true}) },
      });
      const result = await provider.handleWebhook({ rawBody: "{}", headers: {} });
      if (result.received || result.provider !== "paddle") throw new Error("unexpected unsigned webhook");
    `,
      ],
      { cwd: join(temporary, "package"), stdio: "pipe" },
    );
  });

  it("loads the shipped Dodo Next.js bridge with the official adapter", () => {
    const entry = pathToFileURL(
      join(temporary, "package", "dist", "providers", "dodo", "nextjs.js"),
    );
    execFileSync(
      process.execPath,
      [
        "--input-type=module",
        "-e",
        `
      const { createDodoNextWebhookHandler } = await import(process.argv[1]);
      const handler = createDodoNextWebhookHandler({ webhookKey: "whsec_test", getEventSink: () => ({}) });
      if (typeof handler !== "function") throw new Error("expected a handler");
    `,
        entry.href,
      ],
      { cwd: temporary, stdio: "pipe" },
    );
  });
});
