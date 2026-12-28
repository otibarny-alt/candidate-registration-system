"""Preview or apply the UDA training applicant register update."""
import argparse
from collections import Counter
import os
import re

import psycopg
from psycopg.rows import dict_row


def connect(setting, apply):
    options = "-c lock_timeout=5000 -c statement_timeout=30000"
    if not apply:
        options += " -c default_transaction_read_only=on"
    return psycopg.connect(os.environ[setting].strip(), row_factory=dict_row,
                           connect_timeout=10, options=options)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    lock = " FOR UPDATE" if args.apply else ""
    with connect("CANDIDATE_DATABASE_URL", args.apply) as candidates, \
         connect("MASTER_REGISTER_DATABASE_URL", args.apply) as voters:
        if voters.info.dbname != "odm_voter_verification" or not voters.execute(
            "SELECT to_regclass('public.uda_voter_serials') IS NOT NULL AS ok"
        ).fetchone()["ok"]:
            raise SystemExit("Expected the UDA master register. No changes made.")

        state = candidates.execute(
            "SELECT candidate_list_final FROM public.portal_state WHERE party_code = 'UDA'" + lock
        ).fetchone()
        if args.apply and (state is None or state["candidate_list_final"]):
            raise SystemExit("The UDA aspirant list must be open for editing. No changes made.")

        rows = candidates.execute("""
            SELECT id, national_id, approval_status
            FROM public.candidate
            WHERE party_code = 'UDA' AND status = 'active'
            ORDER BY id
        """ + lock).fetchall()
        ids = {str(row["national_id"] or "").strip() for row in rows}
        ids = sorted(i for i in ids if re.fullmatch(r"[0-9]{7,8}", i))
        matched = voters.execute("""
            SELECT national_id, membership_type
            FROM public.master_voters
            WHERE national_id = ANY(%s) AND active
            ORDER BY national_id
        """ + lock, (ids,)).fetchall()
        eligible_ids = {row["national_id"] for row in matched
                        if row["membership_type"] != "Election Official"}
        eligible = [row for row in rows if str(row["national_id"] or "").strip() in eligible_ids]
        statuses = Counter(row["approval_status"] for row in eligible)
        print(f"Active UDA applications: {len(rows)}")
        print(f"Eligible applications: {len(eligible)} | Distinct voter records: {len(eligible_ids)}")
        print(f"Held for review (missing, inactive, invalid ID or Election Official): {len(rows) - len(eligible)}")
        print("Eligible application statuses:", dict(statuses), flush=True)
        if not args.apply or not eligible:
            return

        existing_decisions = statuses["approved"] + statuses["rejected"]
        expected = "RESET UDA DECISIONS" if existing_decisions else "UPDATE UDA APPLICANTS"
        if existing_decisions:
            print(f"This will move {existing_decisions} Accepted or Rejected applications back to Pending.")
        if input(f"Type {expected} to continue: ").strip() != expected:
            raise SystemExit("Cancelled. No changes made.")

        candidate_ids = [row["id"] for row in eligible]
        candidates.execute("""
            CREATE TABLE IF NOT EXISTS public.uda_bulk_pending_history (
                candidate_pk integer NOT NULL,
                previous_status text,
                previous_rejection_reason text,
                previous_rejection_reasons text,
                changed_at timestamptz NOT NULL DEFAULT now()
            )
        """)
        candidates.execute("""
            INSERT INTO public.uda_bulk_pending_history
                (candidate_pk, previous_status, previous_rejection_reason, previous_rejection_reasons)
            SELECT id, approval_status, rejection_reason, rejection_reasons
            FROM public.candidate
            WHERE id = ANY(%s) AND approval_status IS DISTINCT FROM 'pending'
        """, (candidate_ids,))
        life = voters.execute("""
            UPDATE public.master_voters
            SET membership_type = 'Life Member', updated_at = now()
            WHERE national_id = ANY(%s)
              AND membership_type IS DISTINCT FROM 'Life Member'
        """, (sorted(eligible_ids),)).rowcount
        pending = candidates.execute("""
            UPDATE public.candidate
            SET approval_status = 'pending', rejection_reason = NULL, rejection_reasons = NULL
            WHERE id = ANY(%s) AND approval_status IS DISTINCT FROM 'pending'
        """, (candidate_ids,)).rowcount
        voters.commit()
        candidates.commit()
        print(f"Voter records newly marked Life Member: {life} | Applications newly set Pending: {pending}")


if __name__ == "__main__":
    main()
