import React, { useCallback, ChangeEvent, useState } from "react"
import Select from "react-select"
import { isNil } from "ramda"
import { AsyncPaginate, LoadOptions } from "react-select-async-paginate"
import AsyncSelect from "react-select/async"
import { isFeatureEnabled } from "../../util/features"

export interface Option {
  label: string
  value: string
}

export interface Additional {
  offset?: number
  callback?: (options: Option[]) => void
}

interface Props {
  name: string
  id?: string
  classNamePrefix?: string
  value?: null | undefined | string | string[]
  onChange: (event: ChangeEvent<HTMLSelectElement>) => void
  multiple?: boolean
  options: Array<string | Option>
  loadOptions?: LoadOptions<Option, Option[], Additional | undefined>
  placeholder?: string
  defaultOptions?: Option[]
  defaultAdditional?: Additional
  cacheUniques?: ReadonlyArray<any>
  hideSelectedOptions?: boolean
  preserveSearchText?: boolean
  isOptionDisabled?: (option: Option) => boolean
  isOptionSelected?: (option: Option) => boolean
  isClearable?: boolean
  "aria-label"?: string
  // custom renderer for an option (passed through to react-select). `context`
  // distinguishes the dropdown menu from the selected value.
  formatOptionLabel?: (
    option: Option,
    meta: { context: "menu" | "value" },
  ) => React.ReactNode
  // an option's text as screen readers announce it (passed through to
  // react-select). formatOptionLabel only changes what is drawn, so this is how
  // anything it adds reaches assistive technology.
  getOptionLabel?: (option: Option) => string
}

export default function SelectField(props: Props): JSX.Element {
  const {
    value,
    onChange,
    name,
    id,
    classNamePrefix,
    options,
    loadOptions,
    defaultOptions,
    placeholder: initialPlaceholder,
    isOptionDisabled,
    isOptionSelected,
    hideSelectedOptions,
    preserveSearchText = false,
    cacheUniques,
    isClearable,
    "aria-label": ariaLabel,
    formatOptionLabel,
    getOptionLabel,
  } = props
  const [searchText, setSearchText] = useState("")
  const [placeholder, setPlaceholder] = useState("")

  const infiniteScroll = isFeatureEnabled("SELECT_FIELD_INFINITE_SCROLL")

  const multiple = props.multiple ?? false
  const selectOptions = options.map((option) =>
    typeof option === "string" ? { label: option, value: option } : option,
  )
  const debounceTimeout = 300

  const changeHandler = useCallback(
    (newValue: any) => {
      const eventValue = multiple
        ? (Array.isArray(newValue) ? newValue : []).map(
            (option: Option) => option.value,
          )
        : (newValue?.value ?? "")
      onChange({
        target: { value: eventValue, name },
      } as ChangeEvent<HTMLSelectElement>)
    },
    [name, multiple, onChange],
  )

  /**
   * Get or create a select-field Option with the specified value,
   * so it will appear as a selected value even if there is no available
   * select option for it.
   **/
  const getSelectOption = (value: string) => {
    const selectOption = selectOptions.filter(
      (option) => option.value === value,
    )[0]
    return selectOption || { label: value, value: value }
  }

  let selected
  if (multiple) {
    if (!Array.isArray(value)) {
      selected = []
    } else {
      selected = value.map((option) => getSelectOption(option))
    }
  } else {
    if (Array.isArray(value)) {
      throw new Error("Array values should specify multiple=true")
    }
    const isEmpty =
      isNil(value) ||
      (value === "" && !selectOptions.some((option) => option.value === ""))
    selected = isEmpty ? null : getSelectOption(value)
  }

  const handleInputChanged = useCallback(
    (input: string, reason: { action: string }) => {
      if (reason.action === "input-blur") {
        return
      } else if (reason.action === "input-change" && input === "") {
        // User clears the input field.
        setPlaceholder(input)
      }
      setSearchText(input)
    },
    [setSearchText],
  )

  const handleMenuClosed = useCallback(
    () => setPlaceholder(searchText),
    [setPlaceholder, searchText],
  )

  const handleMenuOpen = useCallback(
    () => setSearchText(placeholder ?? ""),
    [setSearchText, placeholder],
  )

  // For AsyncSelect
  const loadOptionsShim = useCallback(
    async (inputValue: string, cb: (options: Option[]) => void) => {
      if (loadOptions) {
        const result = await loadOptions(inputValue, [], { callback: cb })
        return result?.options ?? []
      }
    },
    [loadOptions],
  )

  const commonSelectOptions = {
    className: "w-100 form-input",
    classNamePrefix,
    inputId: id,
    value: selected,
    isMulti: multiple,
    options: selectOptions,
    placeholder: placeholder || initialPlaceholder || null,
    blurInputOnSelect: preserveSearchText ? true : undefined,
    hideSelectedOptions,
    onChange: changeHandler,
    inputValue: preserveSearchText ? searchText : undefined,
    onInputChange: preserveSearchText ? handleInputChanged : undefined,
    onMenuClose: preserveSearchText ? handleMenuClosed : undefined,
    onMenuOpen: preserveSearchText ? handleMenuOpen : undefined,
    isOptionDisabled,
    isOptionSelected,
    isClearable,
    "aria-label": ariaLabel,
    formatOptionLabel,
    getOptionLabel,
    styles: {
      control: (base: any) => ({
        ...base,
        border: 0,
        boxShadow: "none",
      }),
    },
  }

  return loadOptions ? (
    infiniteScroll ? (
      <AsyncPaginate
        {...commonSelectOptions}
        loadOptions={loadOptions}
        defaultOptions={defaultOptions}
        defaultAdditional={props.defaultAdditional}
        cacheUniqs={cacheUniques}
        debounceTimeout={debounceTimeout}
      />
    ) : (
      <AsyncSelect
        {...commonSelectOptions}
        loadOptions={loadOptionsShim}
        defaultOptions={defaultOptions}
      />
    )
  ) : (
    <Select {...commonSelectOptions} />
  )
}
