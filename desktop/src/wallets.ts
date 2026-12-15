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

// Separate from public snapshots and wallet actions. Never persist this response.
export type PrivateWalletAction =
  | { operation: "create"; chainId: number }
  | { operation: "import"; chainId: number; secret: string }
  | { operation: "backup" | "confirm"; chainId: number; address: string };
export const PrivateWalletResultSchema = z.union([
  z
    .object({
      state: z.literal("completed"),
      address: z.string().regex(/^0x[0-9a-f]{40}$/),
    })
    .strict(),
  z
    .object({
      state: z.literal("completed"),
      secret: z.string().min(1).max(4096),
    })
    .strict(),
]);
export type PrivateWalletResult = z.infer<typeof PrivateWalletResultSchema>;
