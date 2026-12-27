"""Preview or transfer West Pokot UDA applicants between voter registers."""
import argparse
from getpass import getpass
import os

import psycopg
from psycopg import sql
from psycopg.rows import dict_row

FIELDS = (
    "first_name", "middle_name", "surname", "full_name", "phone", "gender",
    "date_of_birth", "county", "constituency", "ward", "polling_station",
    "polling_station_code",
)
TAG = "uda-west-pokot-aspirants-transfer"
COLUMNS = ("national_id", "serial_no", "party_membership_number", "source_submission_id", *FIELDS)
INSERT = sql.SQL("INSERT INTO public.master_voters ({}) VALUES ({})").format(
    sql.SQL(", ").join(map(sql.Identifier, COLUMNS)),
    sql.SQL(", ").join(sql.Placeholder() for _ in COLUMNS),
)


def connect(url, readonly):
    options = "-c statement_timeout=30000 -c lock_timeout=5000"
    if readonly:
        options += " -c default_transaction_read_only=on"
    return psycopg.connect(url.strip(), row_factory=dict_row, connect_timeout=10, options=options)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()

    with connect(os.environ["CANDIDATE_DATABASE_URL"], True) as candidates:
        print("Candidate database:", candidates.info.dbname, "| Host:", candidates.info.host)
        applications = candidates.execute("""
            SELECT btrim(national_id) AS national_id
            FROM candidate
            WHERE party_code = 'UDA'
              AND trim(both '_' from regexp_replace(lower(trim(county)), '[^a-z0-9]+', '_', 'g')) = 'west_pokot'
        """).fetchall()
    ids = sorted({row["national_id"] for row in applications
                  if row["national_id"] and row["national_id"].isascii()
                  and row["national_id"].isdigit() and len(row["national_id"]) in (7, 8)})
    print(f"Applications: {len(applications)} | Distinct valid IDs: {len(ids)}", flush=True)
    if len(applications) != 28:
        raise SystemExit("Expected the 28 applications shown in the portal. Verify CANDIDATE_DATABASE_URL. No changes made.")

    with connect(os.environ["MASTER_REGISTER_DATABASE_URL"], not args.apply) as uda, \
         connect(getpass("ODM voter register connection URL: "), not args.apply) as odm:
        print("UDA host:", uda.info.host, "| ODM host:", odm.info.host)
        if uda.info.dbname != "odm_voter_verification" or odm.info.dbname != "odm_master_voters":
            raise SystemExit("Unexpected voter database names. No changes made.")
        guard = uda.execute("""
            SELECT to_regclass('public.uda_voter_serials') IS NOT NULL
               AND EXISTS (
                   SELECT 1 FROM pg_trigger
                   WHERE tgrelid = to_regclass('public.master_voters')
                     AND tgname = 'assign_uda_voter_serial' AND tgenabled IN ('O', 'A')
                     AND NOT tgisinternal
               ) AS ok
        """).fetchone()
        if not guard["ok"]:
            raise SystemExit("UDA serial setup missing. No changes made.")

        source_query = sql.SQL("SELECT national_id, active, {} FROM public.master_voters "
                               "WHERE national_id = ANY(%s) ORDER BY national_id").format(
            sql.SQL(", ").join(map(sql.Identifier, FIELDS)))
        if args.apply:
            source_query += sql.SQL(" FOR UPDATE")
        source = {row["national_id"]: row for row in odm.execute(source_query, (ids,))}
        dest_query = """
            SELECT v.national_id, v.active, v.source_submission_id,
                   v.party_membership_number, s.uda_serial
            FROM public.master_voters v
            LEFT JOIN public.uda_voter_serials s USING (national_id)
            WHERE v.national_id = ANY(%s)
        """
        existing = {row["national_id"]: row for row in uda.execute(dest_query, (ids,))}
        active_source_ids = {key for key, row in source.items() if row["active"]}
        pending = sorted(active_source_ids - existing.keys())
        resume = sorted(key for key in active_source_ids & existing.keys()
                        if existing[key]["source_submission_id"] == TAG
                        and existing[key]["active"] and existing[key]["uda_serial"]
                        and existing[key]["party_membership_number"] == "UDA" + key)
        print("Ready to insert:", len(pending), "| Previously inserted awaiting ODM deactivation:", len(resume))
        print("Other existing UDA records left for review:", len(existing) - len(resume))
        print("Missing in UDA and absent or inactive in ODM:", len(set(ids) - existing.keys() - active_source_ids))
        if not args.apply or not (pending or resume):
            return
        if input("Type TRANSFER WEST POKOT to confirm the counts and database hosts above: ").strip() != "TRANSFER WEST POKOT":
            raise SystemExit("Cancelled. No changes made.")

        for key in pending:
            uda.execute(INSERT, (key, "UDA-XFER-" + key, "UDA" + key, TAG,
                                 *(source[key][field] for field in FIELDS)))
        expected = set(pending + resume)
        def verify_destination():
            verified = {row["national_id"] for row in uda.execute(dest_query, (sorted(expected),))
                        if row["active"] and row["uda_serial"]
                        and row["source_submission_id"] == TAG
                        and row["party_membership_number"] == "UDA" + row["national_id"]}
            if verified != expected:
                raise RuntimeError("UDA verification failed. ODM deactivation was stopped.")

        verify_destination()
        uda.commit()
        verify_destination()
        changed = odm.execute("""
            UPDATE public.master_voters SET active = FALSE, updated_at = now()
            WHERE active AND national_id = ANY(%s)
        """, (sorted(expected),)).rowcount
        if changed != len(expected):
            raise RuntimeError("Unexpected ODM update count. ODM changes rolled back. Review and rerun.")
        odm.commit()
        print(f"Verified in UDA: {len(expected)} | Deactivated in ODM: {changed}")


if __name__ == "__main__":
    main()
