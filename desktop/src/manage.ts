import { z } from "zod";
const kind = z.enum(["spending", "deposit", "plan"]);
const id = z.string().regex(/^[a-zA-Z0-9-]{1,128}$/);
export const ManageSchema = z
  .object({
    pages: z
      .object({
        spending: z.number().int().positive().nullable(),
        deposit: z.number().int().positive().nullable(),
      })
      .strict()
      .optional(),
    audit: z
      .object({
        enabled: z.boolean(),
        pending: z.number().int().nonnegative(),
        synced: z.number().int().nonnegative(),
        needs_review: z.number().int().nonnegative(),
        retryable: z.number().int().nonnegative(),
      })
      .strict()
      .nullable()
      .optional(),
    records: z
      .array(
        z
          .object({
            kind,
            id,
            state: z.string().max(40),
            amount: z.string().regex(/^\d+$/).nullable(),
          })
          .strict(),
      )
      .max(201),
    review: z
      .object({
        kind,
        id,
        digest: id,
        state: z.string().max(40),
        fields: z
          .array(
            z
              .object({
                label: z.string().max(100),
                value: z.string().max(2048),
              })
              .strict(),
          )
          .max(30),
        actions: z
          .array(z.enum(["approve", "reject", "retry", "cancel"]))
          .max(4),
      })
      .strict()
      .nullable(),
  })
  .strict();
export type Management = z.infer<typeof ManageSchema>;
export type ManageRequest = {
  wallet: string;
  chainId: number;
  token: string;
} & (
  | { operation: "read" | "claude" | "audit_retry" }
  | { operation: "history"; kind: "spending" | "deposit"; before: number }
  | { operation: "review"; kind: string; id: string }
  | {
      operation: "decide";
      kind: string;
      id: string;
      digest: string;
      decision: string;
    }
  | { operation: "channel"; id: string; channel: string }
);
