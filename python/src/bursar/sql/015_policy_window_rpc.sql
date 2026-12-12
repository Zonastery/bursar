-- Migration: 015_policy_window_rpc.sql
-- Purpose: Resolve deterministic policy windows.
-- Depends on: Catalog, account, and assignment tables through 007_indexes.sql.
-- Security: Stable invoker arithmetic uses an empty search path and never mutates state.

-- Calculate one rolling, calendar, or assignment-anchored policy window using
-- validated timezone arithmetic. The STABLE result is fixed for the statement
-- and provides window boundaries only; callers own all locking and mutations.
CREATE FUNCTION bursar.policy_period_window(
    p_anchor_at timestamptz,
    p_unit text,
    p_count integer,
    p_anchor text,
    p_timezone text,
    p_at timestamptz DEFAULT statement_timestamp()
)
RETURNS TABLE (
    window_start timestamptz,
    window_end timestamptz
)
LANGUAGE plpgsql STABLE SET search_path TO '' AS $$
DECLARE
    v_step interval;
    v_local timestamp;
    v_month integer;
    v_start_month integer;
    v_anchor_local timestamp;
    v_step_months bigint;
    v_elapsed_months bigint;
    v_periods bigint;
    v_candidate timestamp;
    v_next_candidate timestamp;
BEGIN
    IF (
           p_anchor_at IS NOT NULL
           AND NOT pg_catalog.isfinite(p_anchor_at)
       )
       OR (
           p_anchor = 'plan_assignment'
           AND p_anchor_at IS NULL
       )
       OR p_unit IS NULL
       OR p_unit NOT IN ('second','minute','hour','day','week','month','year')
       OR p_count IS NULL OR p_count < 1
       OR p_anchor IS NULL
       OR p_anchor NOT IN ('calendar','plan_assignment','rolling')
       OR p_timezone IS NULL
       OR NOT bursar.is_valid_timezone(p_timezone)
       OR p_at IS NULL OR NOT pg_catalog.isfinite(p_at)
    THEN
        RAISE EXCEPTION 'invalid policy period' USING ERRCODE = '22023';
    END IF;

    v_step := CASE p_unit WHEN 'second' THEN make_interval(secs => p_count)
                          WHEN 'minute' THEN make_interval(mins => p_count)
                          WHEN 'hour' THEN make_interval(hours => p_count)
                          WHEN 'day' THEN make_interval(days => p_count)
                          WHEN 'week' THEN make_interval(weeks => p_count)
                          WHEN 'month' THEN make_interval(months => p_count)
                          WHEN 'year' THEN make_interval(years => p_count) END;

    IF NOT pg_catalog.isfinite(v_step) OR v_step <= interval '0' THEN
        RAISE EXCEPTION 'invalid policy period' USING ERRCODE = '22023';
    END IF;

    IF p_anchor = 'rolling' THEN
        -- Charges use wall time after the account lock. Transaction start can
        -- precede a visible charge, even one made by this same transaction.
        window_end := p_at;
        window_start := (
            window_end AT TIME ZONE p_timezone - v_step
        ) AT TIME ZONE p_timezone;
        RETURN NEXT;
        RETURN;
    END IF;

    v_local := p_at AT TIME ZONE p_timezone;
    IF p_anchor = 'calendar' THEN
        IF p_unit IN ('month', 'year') THEN
            v_step_months := p_count::bigint * CASE WHEN p_unit = 'year' THEN 12 ELSE 1 END;
            v_month := extract(year FROM v_local)::integer * 12 + extract(month FROM v_local)::integer - 1;
            -- Anchor periods at January 2000, including dates before that epoch.
            v_start_month := v_month - mod(mod(v_month - 24000, v_step_months) + v_step_months, v_step_months);
            v_candidate := make_date(v_start_month / 12, mod(v_start_month, 12) + 1, 1)::timestamp;
        ELSE
            v_candidate := date_bin(
                v_step,
                v_local,
                CASE WHEN p_unit = 'week' THEN timestamp '2000-01-03' ELSE timestamp '2000-01-01' END
            );
        END IF;
        v_next_candidate := v_candidate + v_step;
    ELSE
        v_anchor_local := p_anchor_at AT TIME ZONE p_timezone;

        -- date_bin jumps directly to the current fixed-duration assignment
        -- window. Iterating one second/minute at a time makes old accounts an
        -- unbounded CPU path when a fine-grained policy is configured.
        IF p_unit IN ('second', 'minute', 'hour', 'day', 'week') THEN
            IF v_local < v_anchor_local THEN
                v_candidate := v_anchor_local;
            ELSE
                v_candidate := date_bin(v_step, v_local, v_anchor_local);
            END IF;
            v_next_candidate := v_candidate + v_step;
        ELSE
            v_step_months := p_count::bigint
                * CASE WHEN p_unit = 'year' THEN 12 ELSE 1 END;
            v_elapsed_months :=
                (extract(year FROM v_local)::bigint
                    - extract(year FROM v_anchor_local)::bigint) * 12
                + extract(month FROM v_local)::bigint
                - extract(month FROM v_anchor_local)::bigint;
            v_periods := greatest(v_elapsed_months / v_step_months, 0);

            IF v_periods * v_step_months > 2147483647 THEN
                RAISE EXCEPTION 'invalid policy period'
                    USING ERRCODE = '22023';
            END IF;

            v_candidate := v_anchor_local + make_interval(
                months => (v_periods * v_step_months)::integer
            );
            IF v_candidate > v_local AND v_periods > 0 THEN
                v_periods := v_periods - 1;
                v_candidate := v_anchor_local + make_interval(
                    months => (v_periods * v_step_months)::integer
                );
            END IF;

            IF (v_periods + 1) * v_step_months > 2147483647 THEN
                RAISE EXCEPTION 'invalid policy period'
                    USING ERRCODE = '22023';
            END IF;
            v_next_candidate := v_anchor_local + make_interval(
                months => ((v_periods + 1) * v_step_months)::integer
            );

            IF v_next_candidate <= v_local THEN
                v_periods := v_periods + 1;
                v_candidate := v_next_candidate;
                v_next_candidate := v_anchor_local + make_interval(
                    months => ((v_periods + 1) * v_step_months)::integer
                );
            END IF;
        END IF;
    END IF;

    window_start := v_candidate AT TIME ZONE p_timezone;
    window_end := v_next_candidate AT TIME ZONE p_timezone;

    IF NOT pg_catalog.isfinite(window_start)
       OR NOT pg_catalog.isfinite(window_end)
       OR window_end <= window_start
    THEN
        RAISE EXCEPTION 'invalid policy period' USING ERRCODE = '22023';
    END IF;

    RETURN NEXT;

EXCEPTION
    WHEN datetime_field_overflow OR numeric_value_out_of_range THEN
        RAISE EXCEPTION 'invalid policy period' USING ERRCODE = '22023';
END $$;
