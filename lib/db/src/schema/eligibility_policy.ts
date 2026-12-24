import { sql } from "drizzle-orm";
import { boolean, index, integer, jsonb, pgTable, serial, text, timestamp, uniqueIndex } from "drizzle-orm/pg-core";

// Immutable policy documents. Reverting creates a new version; it never erases history.
export const eligibilityPolicySettingsTable = pgTable("eligibility_policy_settings", {
  id: serial("id").primaryKey(),
  version: integer("version").notNull().unique(),
  isActive: boolean("is_active").notNull().default(true),
  rules: jsonb("rules").notNull().default([]),
  summary: text("summary").notNull().default(""),
  actorId: integer("actor_id"),
  restoredFromVersion: integer("restored_from_version"),
  revalidationSummary: jsonb("revalidation_summary"),
  createdAt: timestamp("created_at", { withTimezone: true }).notNull().defaultNow(),
}, table => [
  index("ix_eligibility_policy_settings_is_active").on(table.isActive),
  uniqueIndex("uq_eligibility_policy_active").on(table.isActive).where(sql`${table.isActive} = true`),
]);
