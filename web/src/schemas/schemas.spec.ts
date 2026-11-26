import { describe, expect, it } from 'vitest'
import Ajv from 'ajv'
import { parse } from 'yaml'
import shepherd from './shepherd.json'
import validYaml from './fixtures/valid.yaml?raw'
import invalidYaml from './fixtures/invalid.yaml?raw'

// display-only keywords consumed by monaco-yaml, unrecognized by ajv
const ajv = new Ajv({ allErrors: true, allowUnionTypes: true, strictTypes: false })
  .addKeyword('errorMessage')
  .addKeyword('patternErrorMessage')
const validate = ajv.compile(shepherd)

describe('shepherd.json', () => {
  it('accepts a real two-crate config', () => {
    const valid = validate(parse(validYaml))
    expect(validate.errors).toBeNull()
    expect(valid).toBe(true)
  })

  it('rejects a bad slot type and an unknown top-level key', () => {
    const valid = validate(parse(invalidYaml))
    expect(valid).toBe(false)
    const paths = validate.errors?.map((e) => e.instancePath + ' ' + e.schemaPath).join('\n')
    expect(paths).toContain('/system/boards/serenity127/slot')
    expect(paths).toMatch(/additionalProperties/)
  })

  it('accepts a §-prefixed key with an explicit :param suffix and a direct value', () => {
    const valid = validate({
      contexts: {
        'serenity.processors': {
          parameters: { '§configureFireflyRx,configureFireflyTx:ids': 'auto' },
        },
      },
    })
    expect(validate.errors).toBeNull()
    expect(valid).toBe(true)
  })

  it('still accepts a bare §-prefixed key mapping to a param object', () => {
    const valid = validate({
      contexts: {
        'serenity.processors': {
          parameters: { '§configureRxBuffers': { ids: [], mode: [] } },
        },
      },
    })
    expect(validate.errors).toBeNull()
    expect(valid).toBe(true)
  })
})
