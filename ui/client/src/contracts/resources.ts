import { z } from "zod";
import { jsonObjectSchema } from "./json";

export const resourceViewSchema = z.object({
  resource_id: z.string().uuid(),
  type_key: z.string(),
  name: z.string(),
  owner_id: z.string(),
  config: jsonObjectSchema.default({}),
  has_secrets: z.boolean().default(false),
  version: z.number().int().min(1),
  created_at: z.string(),
  updated_at: z.string(),
});
export type ResourceView = z.infer<typeof resourceViewSchema>;

export const resourcePageSchema = z.object({
  resources: z.array(resourceViewSchema),
  total: z.number().int().nonnegative(),
  offset: z.number().int().nonnegative(),
  limit: z.number().int().positive(),
});
export type ResourcePage = z.infer<typeof resourcePageSchema>;

export const oauthAppViewSchema = z.object({
  provider_key: z.string(),
  display_name: z.string(),
  authorize_url: z.string(),
  redirect_uri: z.string(),
  default_scopes: z.array(z.string()).default([]),
});
export type OAuthAppView = z.infer<typeof oauthAppViewSchema>;

export const connectionStatusSchema = z.enum(["active", "needs_reauth", "revoked"]);
export type ConnectionStatus = z.infer<typeof connectionStatusSchema>;

export const connectionViewSchema = z.object({
  connection_id: z.string().uuid(),
  tenant_id: z.string(),
  owner_id: z.string(),
  provider_key: z.string(),
  display_name: z.string(),
  status: connectionStatusSchema,
  scopes: z.array(z.string()).default([]),
  grant_version: z.number().int().min(1),
  rotation_generation: z.number().int().nonnegative(),
  access_token_expires_at_epoch_ms: z.number().int().nonnegative(),
  metadata: jsonObjectSchema.default({}),
  created_at_epoch_ms: z.number().int().nonnegative(),
  updated_at_epoch_ms: z.number().int().nonnegative(),
  reauth_reason: z.string().nullable().optional(),
});
export type ConnectionView = z.infer<typeof connectionViewSchema>;

export const oauthStartResultSchema = z.object({
  provider_key: z.string(),
  authorize_url: z.string(),
  state: z.string(),
  expires_at_epoch_ms: z.number().int().nonnegative(),
});
export type OAuthStartResult = z.infer<typeof oauthStartResultSchema>;

export const principalModeSchema = z.enum(["owner", "caller"]);
export type PrincipalMode = z.infer<typeof principalModeSchema>;

export const pinnedConnectionGrantSchema = z.object({
  resource_id: z.string().uuid(),
  provider_key: z.string(),
  principal_mode: principalModeSchema,
  principal_id: z.string(),
  connection_id: z.string().uuid(),
  grant_version: z.number().int().min(1),
  scopes: z.array(z.string()).default([]),
});
export type PinnedConnectionGrant = z.infer<typeof pinnedConnectionGrantSchema>;
