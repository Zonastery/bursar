import { describe, it, expect, beforeAll, afterAll } from "vitest";
import { z } from "zod";
import { readFileSync, writeFileSync, unlinkSync, mkdirSync, rmdirSync } from "fs";
import { tmpdir } from "os";
import { join } from "path";
import { ConfigError } from "../src/errors.js";
import { PricingEngine } from "../src/engine.js";
import { isJsonObject, type JsonObject } from "../src/shared/json.js";

const tmpDir = join(tmpdir(), "bursar-js-test-" + Date.now());

function objectField(value: JsonObject, key: string): JsonObject {
  const field = value[key];
  if (!isJsonObject(field)) {
    throw new TypeError(`Expected '${key}' to be an object`);
  }
  return field;
}

beforeAll(() => {
  mkdirSync(tmpDir, { recursive: true });
  writeFileSync(join(tmpDir, "test.json"), JSON.stringify({ config: { values: { a: "1" } } }));
  writeFileSync(join(tmpDir, "test.yaml"), 'config:\n  values:\n    a: "1"\n');
  // YAML file with Unicode content.
  writeFileSync(
    join(tmpDir, "unicode.yaml"),
    'config:\n  names:\n    "gpt-4-türkçe": "fast"\n    "模型": "multilingual"\n',
  );
  // Valid JSON that is not a valid Bursar config.
  writeFileSync(join(tmpDir, "notconfig.json"), JSON.stringify({ hello: "world" }));
  writeFileSync(join(tmpDir, "valid.yaml"), "version: 1\ncredits: {}\n");
  writeFileSync(join(tmpDir, "empty.json"), "");
  writeFileSync(join(tmpDir, "empty.yaml"), "");
  writeFileSync(join(tmpDir, "empty-object.json"), "{}");
  writeFileSync(join(tmpDir, "duplicate.json"), '{"outer":{"a":1,"\\u0061":2}}');
  writeFileSync(join(tmpDir, "duplicate.yaml"), "outer:\n  a: 1\n  a: 2\n");
  writeFileSync(join(tmpDir, "unsupported.txt"), "{}");
  mkdirSync(join(tmpDir, "a-directory.json"), { recursive: true });
});

afterAll(() => {
  for (const name of [
    "valid.yaml",
    "test.json",
    "test.yaml",
    "unicode.yaml",
    "notconfig.json",
    "empty.json",
    "empty.yaml",
    "empty-object.json",
    "duplicate.json",
    "duplicate.yaml",
    "unsupported.txt",
    "contract-invalid.yaml",
    "contract-invalid.json",
  ]) {
    try {
      unlinkSync(join(tmpDir, name));
    } catch {
      /* ignore */
    }
  }
  try {
    rmdirSync(join(tmpDir, "a-directory.json"));
  } catch {
    /* ignore */
  }
});

describe("loadConfigFile", () => {
  it("returns a validated publishable config", async () => {
    const { loadConfigFile } = await import("../src/load-config-file.js");
    expect(await loadConfigFile(join(tmpDir, "valid.yaml"))).toMatchObject({
      version: 1,
      credits: {},
    });
    await expect(loadConfigFile(join(tmpDir, "notconfig.json"))).rejects.toThrow(ConfigError);
  });
});

describe("loadRawConfigFile", () => {
  it("loads JSON file", async () => {
    const { loadRawConfigFile } = await import("../src/load-config-file.js");
    const result = await loadRawConfigFile(join(tmpDir, "test.json"));
    expect(objectField(objectField(result, "config"), "values")).toEqual({
      a: "1",
    });
  });

  it("loads YAML file", async () => {
    const { loadRawConfigFile } = await import("../src/load-config-file.js");
    const result = await loadRawConfigFile(join(tmpDir, "test.yaml"));
    expect(objectField(objectField(result, "config"), "values")).toEqual({
      a: "1",
    });
  });

  it("throws a clean ConfigError on missing file", async () => {
    const { loadRawConfigFile } = await import("../src/load-config-file.js");
    await expect(loadRawConfigFile(join(tmpDir, "nope.json"))).rejects.toThrow(ConfigError);
    await expect(loadRawConfigFile(join(tmpDir, "nope.json"))).rejects.toThrow(
      /Config file not found/,
    );
  });

  it("throws a clean ConfigError when the path is a directory", async () => {
    const { loadRawConfigFile } = await import("../src/load-config-file.js");
    await expect(loadRawConfigFile(join(tmpDir, "a-directory.json"))).rejects.toThrow(
      /is a directory/,
    );
  });

  it("throws a clean ConfigError on an empty JSON file", async () => {
    const { loadRawConfigFile } = await import("../src/load-config-file.js");
    await expect(loadRawConfigFile(join(tmpDir, "empty.json"))).rejects.toThrow(ConfigError);
  });

  it("throws a clean ConfigError on an empty YAML file", async () => {
    // An empty YAML document parses to `undefined` via js-yaml, not an object.
    const { loadRawConfigFile } = await import("../src/load-config-file.js");
    await expect(loadRawConfigFile(join(tmpDir, "empty.yaml"))).rejects.toThrow(ConfigError);
  });

  it("throws a clean ConfigError on an empty JSON object", async () => {
    const { loadRawConfigFile } = await import("../src/load-config-file.js");
    await expect(loadRawConfigFile(join(tmpDir, "empty-object.json"))).rejects.toThrow(ConfigError);
  });

  it("rejects nested duplicate JSON keys after escape decoding", async () => {
    const { loadRawConfigFile } = await import("../src/load-config-file.js");
    await expect(loadRawConfigFile(join(tmpDir, "duplicate.json"))).rejects.toThrow(
      "Invalid JSON in " + join(tmpDir, "duplicate.json") + ": duplicated mapping key",
    );
  });

  it("rejects duplicate YAML mapping keys", async () => {
    const { loadRawConfigFile } = await import("../src/load-config-file.js");
    await expect(loadRawConfigFile(join(tmpDir, "duplicate.yaml"))).rejects.toThrow(
      /duplicated mapping key/,
    );
  });

  it("loads YAML with Unicode string values", async () => {
    const { loadRawConfigFile } = await import("../src/load-config-file.js");
    const result = await loadRawConfigFile(join(tmpDir, "unicode.yaml"));
    const names = objectField(objectField(result, "config"), "names");
    // unicode keys are preserved
    expect(Object.keys(names)).toContain("gpt-4-türkçe");
    expect(Object.keys(names)).toContain("模型");
  });

  it("leaves schema validation to the config parser", async () => {
    const { loadRawConfigFile } = await import("../src/load-config-file.js");
    const raw = await loadRawConfigFile(join(tmpDir, "notconfig.json"));
    // loadRawConfigFile itself only parses; validation happens at the engine level
    expect(() => PricingEngine.fromDict(raw)).toThrow(ConfigError);
  });

  it("rejects unsupported file extensions", async () => {
    const { loadRawConfigFile } = await import("../src/load-config-file.js");
    await expect(loadRawConfigFile(join(tmpDir, "unsupported.txt"))).rejects.toThrow(
      /Unsupported config file format/,
    );
  });
});

describe("shared YAML file contract", () => {
  it("preserves YAML 1.2 core scalars", async () => {
    const { loadRawConfigFile } = await import("../src/load-config-file.js");
    const data = await loadRawConfigFile(
      join(import.meta.dirname, "../../common/testdata/yaml-core.yaml"),
    );
    expect(data).toMatchObject({
      catalog: { default_plan: "on" },
      plans: { on: { display_name: "2025-01-01", rank: 12 } },
    });
  });

  it.each([
    "x: &a value\ny: *a",
    "x: 1\n---\ny: 2",
    "1: value",
    "x: 1\nx: 2",
    "x: .nan",
    "x:\n  - 1: not-a-string-key",
    "x:\n  - nested: 1\n    nested: 2",
  ])("rejects ambiguous YAML: %s", async (content) => {
    const { loadRawConfigFile } = await import("../src/load-config-file.js");
    const path = join(tmpDir, "contract-invalid.yaml");
    writeFileSync(path, content);
    await expect(loadRawConfigFile(path)).rejects.toThrow(ConfigError);
  });
});

it.each([
  ["contract-invalid.yaml", "- item"],
  ["contract-invalid.yaml", "null"],
  ["contract-invalid.json", "[1, 2]"],
  ["contract-invalid.json", '{"outer":[{"a":1,"a":2}]}'],
  ["contract-invalid.json", '{"a":NaN}'],
])("rejects non-object or ambiguous input in %s: %s", async (name, content) => {
  const { loadRawConfigFile } = await import("../src/load-config-file.js");
  const path = join(tmpDir, name);
  writeFileSync(path, content);
  await expect(loadRawConfigFile(path)).rejects.toThrow(ConfigError);
});

it("normalizes the shared YAML cases without losing decimal precision", async () => {
  const { loadConfigFile } = await import("../src/load-config-file.js");
  const cases = z
    .array(
      z.object({
        name: z.string(),
        content: z.string(),
        accepted: z.boolean(),
        amount: z.string(),
        format: z.string().optional(),
        field: z.string().optional(),
      }),
    )
    .parse(
      JSON.parse(
        readFileSync(
          join(import.meta.dirname, "../../common/testdata/config-file-cases.json"),
          "utf8",
        ),
      ),
    );
  const path = join(tmpDir, "contract-invalid.yaml");
  for (const testCase of cases) {
    const casePath = testCase.format === "json" ? join(tmpDir, "contract-invalid.json") : path;
    writeFileSync(casePath, testCase.content);
    if (!testCase.accepted) {
      await expect(loadConfigFile(casePath), testCase.name).rejects.toThrow(ConfigError);
      continue;
    }
    const config = await loadConfigFile(casePath);
    expect(config, testCase.name).toMatchObject({
      plans: { on: { rank: 12 } },
      pricing: {
        rate_cards: {
          standard: {
            operations: {
              export_report: {
                unmatched: {
                  charge: { [testCase.field ?? "amount"]: testCase.amount },
                },
              },
            },
          },
        },
      },
    });
  }
});
