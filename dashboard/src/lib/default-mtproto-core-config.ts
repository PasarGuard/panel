import { createCoreConfigTemplate } from '@pasarguard/core-kit'

/** The panel's default MTProto core: fake TLS only, with a placeholder TLS domain the admin must replace before it saves. */
export const DEFAULT_MTPROTO_CORE_CONFIG_JSON = createCoreConfigTemplate('mtproto').configJson
