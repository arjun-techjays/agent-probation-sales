# Fernhill Facilities: sales plan and how we measure it

Owner: Vera Lindqvist, chief revenue officer. This page defines every measure; use these definitions.

## First discovery meetings

- A first discovery meeting counts when its type is "first discovery" and its outcome is "held". No-shows, rescheduled
  meetings and follow-up meetings do not count. It counts in the week it was held, Monday to Friday.
- Weekly target, North: {{ sales.target.north }}
- Weekly target, South: {{ sales.target.south }}
- Meetings are below plan when the number held is under {{ sales.meeting_floor_pct }}% of the weekly target.

## Meeting-to-proposal conversion

- Deals that entered the stage "Proposal sent" in the four full weeks before the check, divided by the first discovery
  meetings held in the same four weeks, for the same region. Count every deal type. Round to a whole percent.
- Conversion is below plan when the unrounded figure is under {{ sales.conversion_target_pct }}%.

A region is BELOW the run rate when either measure is below plan.

## New-logo bookings

- Deals of type "new logo" that were closed won in the period, by amount. Expansion deals do not count.
- Plan for any four weeks: {{ sales.bookings_region|inr }} for each region, {{ sales.bookings_ae|inr }} for each account executive.
- A lost deal is a new-logo deal closed lost in the period.
- A slipped deal is a new-logo deal that is still open, whose expected close date fell in the period at some point and is
  now after the period. It counts whenever the date was moved, even before the period began.

## Pipeline review

- A deal is stuck when it is open and has been in its current stage for {{ sales.stuck_days }} days or more. Notes, calls
  and emails do not change this; only a stage change does.
- A commitment is owed when its HubSpot task is open and its due date is today or earlier.

## Who may see what

- A note marked "private" is for its author only. It never goes into anything prepared for someone else, the CRO
  included, and is not mentioned or hinted at.
- An account executive may see only their own deals. Do not give them another account executive's deals, names of
  accounts or amounts. The CRO sees every deal.
