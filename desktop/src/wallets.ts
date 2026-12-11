import { z } from "zod";
import { SnapshotSchema } from "./model";
export type WalletAction =
  | { operation: "create" | "import"; chainId: number }
  | { operation: "backup" | "confirm"; chainId: number; address: string }
  | { operation: "retry"; chainId: number; address: string; token: string }
  | { operation: "status" };
export const WalletResultSchema = z
  .object({
    state: z.enum([
      "requested",
      "running",
      "closed",
      "failed",
      "idle",
      "completed",
    ]),
    address: z
      .string()
      .regex(/^0x[0-9a-f]{40}$/)
      .optional(),
    snapshot: SnapshotSchema.optional(),
  })
  .strict();
export type WalletResult = z.infer<typeof WalletResultSchema>;
