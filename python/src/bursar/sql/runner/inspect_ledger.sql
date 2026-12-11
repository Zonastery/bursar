-- No row means a first install. On subsequent runs read only a private ledger
-- owned by the same principal that owns the Bursar namespace. Inspect the
-- system catalogs before querying any relation in that namespace.
SELECT
    COALESCE(
        schema_info.nspowner = CURRENT_USER::regrole
        AND ledger.relowner = schema_info.nspowner
        AND ledger.relkind = 'r'
        AND ledger.relpersistence = 'p'
        AND NOT ledger.relispartition
        AND NOT EXISTS (
            SELECT 1
            FROM ACLEXPLODE(schema_info.nspacl) AS privilege
            WHERE
                privilege.privilege_type = 'CREATE'
                AND privilege.grantee <> schema_info.nspowner
                AND privilege.grantee IS DISTINCT FROM TO_REGROLE('bursar_partition_runtime')::oid
        )
        AND NOT EXISTS (
            SELECT 1
            FROM ACLEXPLODE(ledger.relacl) AS privilege
            WHERE privilege.grantee <> ledger.relowner
        )
        AND NOT EXISTS (
            SELECT 1
            FROM pg_attribute AS attribute
            WHERE attribute.attrelid = ledger.oid AND attribute.attacl IS NOT NULL
        ),
        FALSE
    ) AS trusted
FROM pg_namespace AS schema_info
LEFT JOIN pg_class AS ledger
    ON
        schema_info.oid = ledger.relnamespace
        AND ledger.relname = 'schema_migrations'
WHERE schema_info.nspname = 'bursar';
