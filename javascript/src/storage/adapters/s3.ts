import { z } from "zod";

import type {
  BillingEventPayloadExport,
  BillingPayloadArchive,
  BillingPayloadArchiveResult,
} from "../ports.js";

export interface S3Credentials {
  accessKeyId: string;
  secretAccessKey: string;
  sessionToken?: string;
}

export interface S3ClientOptions {
  region?: string;
  endpoint?: string;
  forcePathStyle: boolean;
  credentials?: S3Credentials;
}

/** The portion of an AWS PutObjectCommand needed by the archive boundary.
 *
 * Keep this structural contract local so consumers that inject a client do not
 * need to install the optional AWS SDK peer just to type-check this adapter.
 */
export interface S3ArchiveCommand {
  readonly input: S3ArchiveCommandInput;
}

export interface S3ArchiveCommandInput {
  readonly Bucket?: string;
  readonly Key?: string;
  /** AWS SDK streaming bodies vary by runtime and stay opaque at this boundary. */
  readonly Body?: string | object;
  readonly ContentType?: string;
  readonly Metadata?: Readonly<Record<string, string>>;
}

export interface S3ArchiveCommandResult {
  readonly VersionId?: string;
}

export interface S3ArchiveClient {
  send(command: S3ArchiveCommand): Promise<S3ArchiveCommandResult>;
  destroy?(): void;
}

export type S3ArchiveClientFactory = (
  options: S3ClientOptions,
) => S3ArchiveClient | Promise<S3ArchiveClient>;

/**
 * Safe per-object controls. Bucket policy, ACLs, object-lock policy, and object
 * ownership remain the embedding application's responsibility.
 */
export interface S3PutObjectOptions {
  ServerSideEncryption?: "AES256" | "aws:backup" | "aws:fsx" | "aws:kms" | "aws:kms:dsse";
  SSEKMSKeyId?: string;
  SSEKMSEncryptionContext?: string;
  BucketKeyEnabled?: boolean;
  ChecksumAlgorithm?:
    | "CRC32"
    | "CRC32C"
    | "CRC64NVME"
    | "MD5"
    | "SHA1"
    | "SHA256"
    | "SHA512"
    | "XXHASH128"
    | "XXHASH3"
    | "XXHASH64";
  ChecksumCRC32?: string;
  ChecksumCRC32C?: string;
  ChecksumCRC64NVME?: string;
  ChecksumSHA1?: string;
  ChecksumSHA256?: string;
  ChecksumSHA512?: string;
  ChecksumMD5?: string;
  ChecksumXXHASH64?: string;
  ChecksumXXHASH3?: string;
  ChecksumXXHASH128?: string;
}

export interface S3BillingArchiveOptions {
  bucket: string;
  /** Omit to use the AWS SDK's normal region provider chain. */
  region?: string;
  /** Omit to use the AWS SDK's normal credential provider chain. */
  credentials?: S3Credentials;
  endpoint?: string;
  forcePathStyle?: boolean;
  prefix?: string;
  /** Use an already configured client. It is not destroyed by default. */
  client?: S3ArchiveClient;
  /** Lazily construct a client. Factory-created clients are owned by default. */
  clientFactory?: S3ArchiveClientFactory;
  /** Override client ownership. Defaults to false for `client`, true otherwise. */
  ownsClient?: boolean;
  /** Optional encryption and checksum controls applied to every archived object. */
  putObject?: Readonly<S3PutObjectOptions>;
}

function requireNonEmpty(value: string, name: string): string {
  const normalized = value.trim();
  if (!normalized) throw new TypeError(`${name} must not be empty`);
  return normalized;
}

function normalizePrefix(prefix: string | undefined): string {
  const value = prefix ?? "bursar";
  let start = 0;
  while (start < value.length && value[start] === "/") start += 1;

  let end = value.length;
  while (end > start && value[end - 1] === "/") end -= 1;

  return value.slice(start, end);
}

/** Archives received billing webhook envelopes under deterministic keys. */
export class S3BillingArchive implements BillingPayloadArchive {
  private readonly bucket: string;
  private readonly prefix: string;
  private readonly clientFactory: S3ArchiveClientFactory;
  private readonly clientOptions: S3ClientOptions;
  private readonly ownsClient: boolean;
  private readonly putObject: Readonly<S3PutObjectOptions>;
  private clientPromise: Promise<S3ArchiveClient> | null = null;
  private readonly activeArchives = new Set<Promise<BillingPayloadArchiveResult>>();
  private closePromise: Promise<void> | null = null;
  private closed = false;

  constructor(options: S3BillingArchiveOptions) {
    if (options.client && options.clientFactory) {
      throw new TypeError("S3 client and clientFactory are mutually exclusive");
    }
    this.bucket = requireNonEmpty(options.bucket, "S3 bucket");
    this.prefix = normalizePrefix(options.prefix);
    this.ownsClient = options.ownsClient ?? options.client === undefined;
    this.putObject = { ...options.putObject };

    const region = options.region ? requireNonEmpty(options.region, "S3 region") : undefined;
    const endpoint = options.endpoint
      ? requireNonEmpty(options.endpoint, "S3 endpoint")
      : undefined;
    let credentials: S3Credentials | undefined;
    if (options.credentials) {
      credentials = {
        accessKeyId: requireNonEmpty(options.credentials.accessKeyId, "S3 access key ID"),
        secretAccessKey: requireNonEmpty(
          options.credentials.secretAccessKey,
          "S3 secret access key",
        ),
      };
      if (options.credentials.sessionToken) {
        credentials.sessionToken = requireNonEmpty(
          options.credentials.sessionToken,
          "S3 session token",
        );
      }
    }
    this.clientOptions = {
      forcePathStyle: options.forcePathStyle ?? false,
    };
    if (region) this.clientOptions.region = region;
    if (endpoint) this.clientOptions.endpoint = endpoint;
    if (credentials) this.clientOptions.credentials = credentials;
    const providedClient = options.client;
    if (providedClient) {
      this.clientFactory = () => providedClient;
      return;
    }
    if (options.clientFactory) {
      this.clientFactory = options.clientFactory;
      return;
    }
    this.clientFactory = async () => {
      const { S3Client } = await import("@aws-sdk/client-s3");
      return new S3Client(this.clientOptions);
    };
  }

  archive(event: BillingEventPayloadExport): Promise<BillingPayloadArchiveResult> {
    if (this.closed) return Promise.reject(new Error("S3 billing archive has been closed"));
    const pending = this.archiveEvent(event);
    this.activeArchives.add(pending);
    void pending.then(
      () => this.activeArchives.delete(pending),
      () => this.activeArchives.delete(pending),
    );
    return pending;
  }

  private async archiveEvent(
    event: BillingEventPayloadExport,
  ): Promise<BillingPayloadArchiveResult> {
    if (!event.envelope) {
      throw new Error(`Billing event ${event.eventId} has no PostgreSQL payload to archive`);
    }
    const receivedAt = new Date(event.receivedAt);
    if (Number.isNaN(receivedAt.getTime()) || !/(?:Z|[+-]\d{2}:?\d{2})$/i.test(event.receivedAt)) {
      throw new Error(`Billing event ${event.eventId} has an invalid receivedAt timestamp`);
    }

    const day = receivedAt.toISOString().slice(0, 10).replaceAll("-", "/");
    const key = [
      this.prefix,
      "tenants",
      event.tenantId,
      "billing-events",
      day,
      `${event.eventId}.json`,
    ]
      .filter(Boolean)
      .join("/");
    const [{ PutObjectCommand }, client] = await Promise.all([
      import("@aws-sdk/client-s3"),
      this.getClient(),
    ]);
    let envelope = JSON.stringify(event.envelope);
    if (event.rawEnvelope !== undefined) {
      let parsed: unknown;
      try {
        parsed = JSON.parse(event.rawEnvelope);
      } catch {
        throw new Error("Billing event raw envelope must be a JSON object");
      }
      if (!z.record(z.string(), z.json()).safeParse(parsed).success)
        throw new Error("Billing event raw envelope must be a JSON object");
      envelope = event.rawEnvelope;
    }
    const header = JSON.stringify({
      schema: "bursar.billing-event-envelope.v1",
      tenantId: event.tenantId,
      eventId: event.eventId,
      provider: event.provider,
      providerEnvironment: event.providerEnvironment,
      providerEventId: event.providerEventId,
      eventType: event.eventType,
      receivedAt: event.receivedAt,
      completedAt: event.completedAt,
    });
    const command = new PutObjectCommand({
      ...this.putObject,
      Bucket: this.bucket,
      Key: key,
      Body: new TextEncoder().encode(`${header.slice(0, -1)},"envelope":${envelope}}`),
      ContentType: "application/json",
      Metadata: {
        "bursar-tenant-id": event.tenantId,
        "bursar-event-id": event.eventId,
        "bursar-provider": event.provider,
        "bursar-environment": event.providerEnvironment,
      },
    });
    const result = await client.send(command);
    return { key, versionId: result.VersionId ?? null };
  }

  close(): Promise<void> {
    if (this.closePromise) return this.closePromise;
    this.closed = true;
    this.closePromise = this.closeClient();
    return this.closePromise;
  }

  private async closeClient(): Promise<void> {
    await Promise.allSettled(this.activeArchives);
    if (!this.clientPromise) return;
    const client = await this.clientPromise;
    this.clientPromise = null;
    if (this.ownsClient) client.destroy?.();
  }

  private getClient(): Promise<S3ArchiveClient> {
    if (!this.clientPromise) {
      this.clientPromise = Promise.resolve()
        .then(() => this.clientFactory(this.clientOptions))
        .then((client) => {
          const parsed = z
            .object({ send: z.function(), destroy: z.function().optional() })
            .safeParse(client);
          if (!parsed.success) {
            throw new TypeError("S3 client must provide send() and an optional destroy()");
          }
          return client;
        })
        .catch((error) => {
          this.clientPromise = null;
          throw error;
        });
    }
    return this.clientPromise;
  }
}
