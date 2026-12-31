import { Switch } from '@/components/ui/switch'
import {
  FieldMessages,
  OtherFieldMessages,
  ParsedTextField,
  SelectField,
  StreamFormHint,
  StringListField,
  TrimmedTextField,
  type StreamFormT,
} from '@/features/core-editor/components/xray/stream-form-inputs'
import { useInvalidFieldsReporter } from '@/features/core-editor/components/xray/stream-form-validity'
import { cleanStringList, formatJsonObjectInput, formatNumberInput, isPlainObject, parseJsonObjectInput, setRecordKey, type ParsedInput } from '@/features/core-editor/kit/stream-form-fields'
import type { StreamFieldIssue } from '@/features/core-editor/kit/stream-form-fields'
import {
  applyXdriveService,
  isXdriveGoogleDriveService,
  parseXdriveNumberInput,
  setXdriveGoogleDriveSecret,
  setXdriveS3Config,
  setXdriveS3Secret,
  XDRIVE_TUNING_FIELDS,
  xdriveGoogleDriveSecrets,
  xdriveS3Config,
  xdriveS3Secrets,
  xdriveServiceSelectOptions,
  type XdriveTuningField,
} from '@/features/core-editor/kit/xdrive-fields'
import { XDRIVE_DEFAULTS, XDRIVE_LIMITS, type XDriveService } from '@pasarguard/xray-config-kit'

export interface XdriveSettingsFieldsProps {
  /** the xdrive transport model (inbound, keeps `type`) or `streamSettings.xdriveSettings` (outbound) */
  value: Record<string, unknown>
  onChange: (next: Record<string, unknown>) => void
  issues: readonly StreamFieldIssue[]
  onInvalidInputsChange: (fields: readonly string[]) => void
  t: StreamFormT
  /** Issue fields the surrounding form shows under its own inputs (for example `transport` and `security` under the outbound stream selects); the box does not repeat them. */
  shownElsewhere?: readonly string[]
}

function tuningLabel(field: XdriveTuningField, t: StreamFormT): string {
  switch (field) {
    case 'segmentBytes':
      return t('coreEditor.xdrive.segmentBytes', { defaultValue: 'Segment size (bytes)' })
    case 'flushIntervalMs':
      return t('coreEditor.xdrive.flushIntervalMs', { defaultValue: 'Flush interval (ms)' })
    case 'pollIntervalMs':
      return t('coreEditor.xdrive.pollIntervalMs', { defaultValue: 'Poll interval (ms)' })
    case 'maxPollIntervalMs':
      return t('coreEditor.xdrive.maxPollIntervalMs', { defaultValue: 'Max poll interval (ms)' })
    case 'sessionTtlSeconds':
      return t('coreEditor.xdrive.sessionTtlSeconds', { defaultValue: 'Session TTL (seconds)' })
    case 'concurrency':
      return t('coreEditor.xdrive.concurrency', { defaultValue: 'Concurrency' })
    case 'eagerWindowMs':
      return t('coreEditor.xdrive.eagerWindowMs', { defaultValue: 'Eager window (ms)' })
    case 'holeTimeoutMs':
      return t('coreEditor.xdrive.holeTimeoutMs', { defaultValue: 'Hole timeout (ms)' })
  }
}

function tuningHint(field: XdriveTuningField, t: StreamFormT): string | undefined {
  if (field === 'segmentBytes') return t('coreEditor.xdrive.capHint', { max: XDRIVE_LIMITS.segmentBytes, defaultValue: 'Xray caps this at {{max}}.' })
  if (field === 'concurrency') return t('coreEditor.xdrive.capHint', { max: XDRIVE_LIMITS.concurrency, defaultValue: 'Xray caps this at {{max}}.' })
  return undefined
}

function withEmptyObjectUnset(parsed: ParsedInput<Record<string, unknown> | undefined>): ParsedInput<Record<string, unknown> | undefined> {
  if (parsed.ok && parsed.value !== undefined && Object.keys(parsed.value).length === 0) return { ok: true, value: undefined }
  return parsed
}

const parseXmuxInput = (raw: string) => withEmptyObjectUnset(parseJsonObjectInput(raw))

/** XDrive transport settings shared by the inbound and outbound forms (XDrive runs on VLESS only). */
export function XdriveSettingsFields({ value, onChange, issues, onInvalidInputsChange, t, shownElsewhere = [] }: XdriveSettingsFieldsProps) {
  const report = useInvalidFieldsReporter(onInvalidInputsChange)
  const service = typeof value.service === 'string' ? value.service : ''
  const isGoogleDrive = isXdriveGoogleDriveService(service)
  const isTemplate = service === 'template'
  const isS3 = service === 's3'
  const isDB = service === 'db'
  const endpoint = value.endpoint || value.remoteFolder
  const redis = isDB && /^redis:\/\//i.test(String(endpoint))
  const db = isPlainObject(value.db) ? value.db : {}
  const setDB = (key: string, next: unknown) => setKey('db', setRecordKey(db, key, next))
  const dbLabels: Record<string, string> = {
    autoCreateTable: t('coreEditor.xdrive.autoCreateTable', { defaultValue: 'Create table automatically' }),
    disablePrefetch: t('coreEditor.xdrive.disablePrefetch', { defaultValue: 'Disable prefetch' }),
    deleteBatchSize: t('coreEditor.xdrive.deleteBatchSize', { defaultValue: 'Delete batch size' }),
    prefetchCount: t('coreEditor.xdrive.prefetchCount', { defaultValue: 'Prefetch segments' }),
    prefetchBytes: t('coreEditor.xdrive.prefetchBytes', { defaultValue: 'Prefetch limit (bytes)' }),
    maxOpenConns: t('coreEditor.xdrive.maxOpenConns', { defaultValue: 'Maximum open connections' }),
    maxIdleConns: t('coreEditor.xdrive.maxIdleConns', { defaultValue: 'Maximum idle connections' }),
  }
  const dbSecrets = Array.isArray(value.secrets) ? value.secrets : []
  const [username, password] = dbSecrets.length === 1 ? ['', dbSecrets[0]] : dbSecrets
  const setCredentials = (user = '', pass = '') => setKey('secrets', redis && !user ? [pass] : [user, pass])
  const secrets = xdriveGoogleDriveSecrets(value)
  const s3 = xdriveS3Config(value)
  const s3Secrets = xdriveS3Secrets(value)
  const shownFields = [
    'service',
    'remoteFolder', 'endpoint',
    ...(isGoogleDrive || isTemplate || isS3 || isDB ? ['secrets'] : []),
    ...(isTemplate ? ['template'] : []),
    ...(isS3 ? ['s3', 's3.region', 's3.prefix'] : []),
    'xmux',
    ...XDRIVE_TUNING_FIELDS,
    ...shownElsewhere,
  ]

  const serviceLabel = (option: string): string => {
    if (option === 'db') return t('coreEditor.xdrive.database', { defaultValue: 'Database' })
    if (option === 'local') return t('coreEditor.xdrive.serviceLocal', { defaultValue: 'Local folder (local)' })
    if (option === 'template') return t('coreEditor.xdrive.serviceTemplate', { defaultValue: 'Custom template (template)' })
    if (option === 's3') return t('coreEditor.xdrive.serviceS3', { defaultValue: 'Amazon S3 / S3-compatible (s3)' })
    // Xray's own service name, in either spelling.
    if (isXdriveGoogleDriveService(option)) return 'Google Drive'
    return option
  }

  let folderLabel: string
  let folderHint: string | undefined
  if (service === 'local') {
    folderLabel = t('coreEditor.xdrive.folderLocal', { defaultValue: 'Folder path' })
    folderHint = t('coreEditor.xdrive.folderLocalHint', { defaultValue: 'A directory both sides can reach, mostly for testing.' })
  } else if (isGoogleDrive) {
    folderLabel = t('coreEditor.xdrive.folderGoogleDrive', { defaultValue: 'Folder ID' })
    folderHint = t('coreEditor.xdrive.folderGoogleDriveHint', { defaultValue: 'The ID of the Drive folder both sides share.' })
  } else if (isDB || isS3) {
    folderLabel = isDB ? t('coreEditor.xdrive.dbEndpoint', { defaultValue: 'Database endpoint' }) : t('coreEditor.xdrive.bucketURL', { defaultValue: 'Bucket URL' })
    folderHint = isDB ? 'mysql://host/database/table · postgres://host/database/table · redis://host/0' : 'https://s3.example.org/bucket'
  } else {
    folderLabel = t('coreEditor.xdrive.folderTemplate', { defaultValue: 'Folder' })
    folderHint = isTemplate ? t('coreEditor.xdrive.folderTemplateHint', { defaultValue: 'Optional. The template reads it as {folder}.' }) : undefined
  }

  const setKey = (key: string, next: unknown) => onChange(setRecordKey(value, key, next))
  const setSecret = (index: 0 | 1 | 2, text: string | undefined) => onChange(setXdriveGoogleDriveSecret(value, index, text))

  return (
    <div className="grid w-full min-w-0 gap-3 rounded-md border p-3 sm:col-span-2">
      <div className="grid gap-1">
        <p className="text-sm font-medium">{t('coreEditor.xdrive.title', { defaultValue: 'XDrive' })}</p>
        {!isDB && <StreamFormHint>{t('coreEditor.xdrive.tlsHint', { defaultValue: 'With XDrive, TLS settings only shape the HTTPS client that talks to the storage API.' })}</StreamFormHint>}
      </div>

      <div className="grid gap-3 sm:grid-cols-2">
        <SelectField
          label={t('coreEditor.xdrive.service', { defaultValue: 'Storage service' })}
          value={service}
          options={xdriveServiceSelectOptions(value.service).map(option => ({ value: option, label: serviceLabel(option) }))}
          onValueChange={next => {
            // The options other than the stored one all come from the kit's service list.
            if (next !== service) onChange(applyXdriveService(value, next as XDriveService))
          }}
        >
          <FieldMessages issues={issues} field="service" />
        </SelectField>
        <TrimmedTextField label={folderLabel} hint={folderHint} stored={endpoint} onValue={next => {
          const updated = setRecordKey(value, 'remoteFolder', undefined)
          if (isDB && next && /^(redis|mysql|postgres):\/\//i.test(next)) {
            const toRedis = /^redis:\/\//i.test(next)
            if (toRedis && !redis) {
              updated.db = db.prefix ? { prefix: db.prefix } : undefined
              updated.secrets = !username ? [password ?? ''] : [username, password ?? '']
            } else if (!toRedis) {
              updated.db = setRecordKey(db, 'prefix', undefined)
              if (dbSecrets.length === 1) updated.secrets = ['', dbSecrets[0]]
            }
          }
          onChange(setRecordKey(updated, 'endpoint', next))
        }}>
          <FieldMessages issues={issues} field="endpoint" />
          <FieldMessages issues={issues} field="remoteFolder" />
        </TrimmedTextField>
      </div>

      {isGoogleDrive && (
        <div className="grid w-full min-w-0 gap-3">
          <div className="grid gap-3 sm:grid-cols-3">
            <TrimmedTextField label={t('coreEditor.xdrive.clientId', { defaultValue: 'Client ID' })} stored={secrets[0]} onValue={next => setSecret(0, next)} />
            <TrimmedTextField label={t('coreEditor.xdrive.clientSecret', { defaultValue: 'Client secret' })} password stored={secrets[1]} onValue={next => setSecret(1, next)} />
            <TrimmedTextField label={t('coreEditor.xdrive.refreshToken', { defaultValue: 'Refresh token' })} password stored={secrets[2]} onValue={next => setSecret(2, next)} />
          </div>
          <StreamFormHint>{t('coreEditor.xdrive.googleDriveHint', { defaultValue: 'OAuth credentials of the Google account that owns the folder.' })}</StreamFormHint>
          <FieldMessages issues={issues} field="secrets" />
        </div>
      )}

      {isTemplate && (
        <>
          <StringListField
            label={t('coreEditor.xdrive.secrets', { defaultValue: 'Secrets' })}
            hint={t('coreEditor.xdrive.secretsHint', { defaultValue: 'The template reads them as {secret0}, {secret1} and so on.' })}
            placeholder={t('coreEditor.stringArrayPopover.noValuesPlaceholder', { defaultValue: 'No values' })}
            value={cleanStringList(value.secrets)}
            onChange={list => setKey('secrets', list.length > 0 ? list : undefined)}
            t={t}
          >
            <FieldMessages issues={issues} field="secrets" />
          </StringListField>
          <ParsedTextField
            label={t('coreEditor.xdrive.template', { defaultValue: 'Template (JSON object)' })}
            hint={t('coreEditor.xdrive.templateHint', { defaultValue: 'Describes the storage API requests.' })}
            multiline
            stored={isPlainObject(value.template) ? value.template : undefined}
            parse={parseJsonObjectInput}
            format={formatJsonObjectInput}
            invalidMessage={t('coreEditor.xdrive.templateInvalid', { defaultValue: 'The template must be a JSON object.' })}
            onValue={next => setKey('template', next)}
            onValidityChange={invalid => report('template', invalid)}
          >
            <FieldMessages issues={issues} field="template" />
          </ParsedTextField>
        </>
      )}

      {isDB && (
        <div className="grid gap-3 sm:grid-cols-2">
          <TrimmedTextField label={t('coreEditor.xdrive.dbUser', { defaultValue: 'Database username' })} stored={username} onValue={next => setCredentials(next, password)} />
          <TrimmedTextField password label={t('coreEditor.xdrive.dbPassword', { defaultValue: 'Database password' })} stored={password} onValue={next => setCredentials(username, next)} />
          <FieldMessages issues={issues} field="secrets" />
          {redis ? (
            <TrimmedTextField label={t('coreEditor.xdrive.prefix', { defaultValue: 'Object prefix' })} stored={db.prefix} onValue={next => setDB('prefix', next)} />
          ) : (
            <>
              {(['autoCreateTable', 'disablePrefetch'] as const).map(key => (
                <div className="flex items-center justify-between gap-3" key={key}>
                  <span className="text-sm font-medium">{dbLabels[key]}</span>
                  <Switch aria-label={dbLabels[key]} checked={Boolean(db[key] ?? (key === 'autoCreateTable'))} onCheckedChange={checked => setDB(key, checked)} />
                </div>
              ))}
              {['deleteBatchSize', 'prefetchCount', 'prefetchBytes', 'maxOpenConns', 'maxIdleConns'].map(key => (
                <ParsedTextField key={key} label={dbLabels[key]}
                  stored={typeof db[key] === 'number' ? (db[key] as number) : undefined}
                  parse={parseXdriveNumberInput} format={formatNumberInput}
                  invalidMessage={t('coreEditor.xdrive.numberInvalid', { defaultValue: 'Enter a whole number from 0 to 4294967295.' })}
                  onValue={next => setDB(key, next)} onValidityChange={invalid => report('db.' + key, invalid)} />
              ))}
            </>
          )}
        </div>
      )}

      {isS3 && (
        <div className="grid w-full min-w-0 gap-3">
          <div className="grid gap-3 sm:grid-cols-2">
            <TrimmedTextField
              label={t('coreEditor.xdrive.s3Region', { defaultValue: 'Region' })}
              placeholder="us-east-1"
              stored={s3.region}
              onValue={next => onChange(setXdriveS3Config(value, 'region', next ?? ''))}
            >
              <FieldMessages issues={issues} field="s3/region" />
            </TrimmedTextField>
            <TrimmedTextField
              label={t('coreEditor.xdrive.prefix', { defaultValue: 'Object prefix' })}
              placeholder="xdrive"
              stored={s3.prefix}
              onValue={next => onChange(setXdriveS3Config(value, 'prefix', next ?? ''))}
            >
              <FieldMessages issues={issues} field="s3/prefix" />
            </TrimmedTextField>
          </div>
          <div className="grid gap-3 sm:grid-cols-3">
            <TrimmedTextField
              label={t('coreEditor.xdrive.s3AccessKeyId', { defaultValue: 'Access Key ID' })}
              stored={s3Secrets[0]}
              onValue={next => onChange(setXdriveS3Secret(value, 0, next))}
            />
            <TrimmedTextField
              label={t('coreEditor.xdrive.s3SecretAccessKey', { defaultValue: 'Secret Access Key' })}
              password
              stored={s3Secrets[1]}
              onValue={next => onChange(setXdriveS3Secret(value, 1, next))}
            />
            <TrimmedTextField
              label={t('coreEditor.xdrive.s3SessionToken', { defaultValue: 'Session Token (optional)' })}
              password
              stored={s3Secrets[2]}
              onValue={next => onChange(setXdriveS3Secret(value, 2, next))}
            />
          </div>
          <StreamFormHint>{t('coreEditor.xdrive.s3Hint', { defaultValue: 'Provide credentials and bucket configuration for S3 storage.' })}</StreamFormHint>
          <FieldMessages issues={issues} field="s3" />
          <FieldMessages issues={issues} field="secrets" />
        </div>
      )}

      <ParsedTextField
        label={t('coreEditor.xdrive.xmux', { defaultValue: 'XMUX (JSON object)' })}
        hint={t('coreEditor.xdrive.xmuxHint', {
          defaultValue: 'Optional connection reuse limits, as in XHTTP. Set maxConnections or maxConcurrency, not both.',
        })}
        multiline
        stored={isPlainObject(value.xmux) ? (value.xmux as Record<string, unknown>) : undefined}
        parse={parseXmuxInput}
        format={formatJsonObjectInput}
        invalidMessage={t('coreEditor.xdrive.xmuxInvalid', { defaultValue: 'XMUX must be a JSON object.' })}
        onValue={next => setKey('xmux', next)}
        onValidityChange={invalid => report('xmux', invalid)}
      >
        <FieldMessages issues={issues} field="xmux" />
      </ParsedTextField>

      <div className="grid gap-1">
        <p className="text-sm font-medium">{t('coreEditor.xdrive.tuning', { defaultValue: 'Tuning' })}</p>
        <StreamFormHint>{t('coreEditor.xdrive.tuningHint', { defaultValue: 'Empty or 0 uses the Xray default shown in each field.' })}</StreamFormHint>
      </div>
      <div className="grid gap-3 sm:grid-cols-2">
        {XDRIVE_TUNING_FIELDS.map(field => (
          <ParsedTextField
            key={field}
            label={tuningLabel(field, t)}
            hint={tuningHint(field, t)}
            placeholder={String(XDRIVE_DEFAULTS[field])}
            stored={typeof value[field] === 'number' ? (value[field] as number) : undefined}
            parse={parseXdriveNumberInput}
            format={formatNumberInput}
            invalidMessage={t('coreEditor.xdrive.numberInvalid', { defaultValue: 'Enter a whole number from 0 to 4294967295.' })}
            onValue={next => setKey(field, next)}
            onValidityChange={invalid => report(field, invalid)}
          >
            <FieldMessages issues={issues} field={field} />
          </ParsedTextField>
        ))}
      </div>

      <OtherFieldMessages issues={issues} shownFields={shownFields} />
    </div>
  )
}
