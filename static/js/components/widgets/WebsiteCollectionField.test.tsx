import React from "react"
import { render, waitFor } from "@testing-library/react"

import { IntegrationTestHelper } from "../../testing_utils"
import WebsiteCollectionField, {
  courseDetailsText,
  courseOptionText,
  renderCourseOptionLabel,
} from "./WebsiteCollectionField"

import * as websiteHooks from "../../hooks/websites"
import { Website } from "../../types/websites"
import { makeWebsiteDetail, makeWebsites } from "../../util/factories/websites"

jest.mock("../../hooks/websites", () => ({
  ...jest.requireActual("../../hooks/websites"),
  useWebsiteSelectOptions: jest.fn(),
  fetchWebsiteOptionsByUrlPath: jest.fn(),
}))
const useWebsiteSelectOptions = jest.mocked(
  websiteHooks.useWebsiteSelectOptions,
)
const fetchWebsiteOptionsByUrlPath = jest.mocked(
  websiteHooks.fetchWebsiteOptionsByUrlPath,
)

let capturedSortableSelectProps: any = null
jest.mock("./SortableSelect", () => {
  return {
    __esModule: true,
    default: (props: any) => {
      capturedSortableSelectProps = props
      return (
        <div data-testid="sortable-select">
          {props.value?.map((item: any) => (
            <span key={item.id} data-testid={`sortable-item-${item.id}`}>
              {item.title}
            </span>
          ))}
          <button
            data-testid="add-item"
            onClick={() => {
              if (props.options?.[0]) {
                props.onChange([props.options[0].value])
              }
            }}
          >
            Add
          </button>
        </div>
      )
    },
  }
})

describe("WebsiteCollectionField", () => {
  let helper: IntegrationTestHelper,
    onChange: jest.Mock,
    websites: Website[],
    websiteOptions: websiteHooks.WebsiteOption[]

  beforeEach(() => {
    helper = new IntegrationTestHelper()
    onChange = jest.fn()
    websites = makeWebsites()
    // The real widget keys options by url_path (useWebsiteSelectOptions("url_path"))
    websiteOptions = websiteHooks.formatWebsiteOptions(websites, "url_path")
    useWebsiteSelectOptions.mockReturnValue({
      options: websiteOptions,
      loadOptions: jest.fn().mockResolvedValue({ options: [] }),
    })
    fetchWebsiteOptionsByUrlPath.mockResolvedValue([])
    capturedSortableSelectProps = null
  })

  it("should pass published=true to the useWebsiteSelectOptions", async () => {
    helper.render(
      <WebsiteCollectionField
        onChange={onChange}
        name="test-site-collection"
        value={[]}
      />,
    )
    await waitFor(() => {
      expect(useWebsiteSelectOptions).toHaveBeenCalledWith("url_path", true)
    })
  })

  it("passes the raw options and an option renderer down to SortableSelect", async () => {
    helper.render(
      <WebsiteCollectionField
        onChange={onChange}
        name="test-site-collection"
        value={[]}
      />,
    )
    await waitFor(() => {
      expect(capturedSortableSelectProps).not.toBeNull()
    })
    // labels stay the clean title -- term/year are rendered via formatOptionLabel
    expect(capturedSortableSelectProps.options).toEqual(websiteOptions)
    expect(capturedSortableSelectProps.defaultOptions).toEqual(websiteOptions)
    expect(typeof capturedSortableSelectProps.formatOptionLabel).toBe(
      "function",
    )
  })

  it("gives the select a class prefix, which forms.scss uses to style the selected option", async () => {
    helper.render(
      <WebsiteCollectionField
        onChange={onChange}
        name="test-site-collection"
        value={[]}
      />,
    )
    await waitFor(() => {
      expect(capturedSortableSelectProps).not.toBeNull()
    })
    expect(capturedSortableSelectProps.classNamePrefix).toBe("course-picker")
  })

  it("should let the user add a website, saving the clean title (no term/year)", async () => {
    const course = makeWebsiteDetail({
      title: "Introduction to Linguistics",
      term: "Fall",
      year: "2005",
    })
    const courseOptions = websiteHooks.formatWebsiteOptions(
      [course],
      "url_path",
    )
    useWebsiteSelectOptions.mockReturnValue({
      options: courseOptions,
      loadOptions: jest.fn().mockResolvedValue({ options: [] }),
    })

    helper.render(
      <WebsiteCollectionField
        onChange={onChange}
        name="test-site-collection"
        value={[]}
      />,
    )
    await waitFor(() => {
      expect(capturedSortableSelectProps?.options?.length).toBeGreaterThan(0)
    })
    capturedSortableSelectProps.onChange([course.url_path])
    // the persisted title stays clean -- term/year are display-only
    expect(onChange).toHaveBeenCalledWith({
      target: {
        name: "test-site-collection",
        value: [
          {
            id: course.url_path,
            title: "Introduction to Linguistics",
          },
        ],
      },
    })
  })

  it("should disable website options that have already been selected", async () => {
    expect(websites.length).toBeGreaterThan(2)
    const value = websites.slice(2).map((website) => ({
      id: website.url_path ?? website.name,
      title: website.title,
    }))
    helper.render(
      <WebsiteCollectionField
        onChange={onChange}
        name="test-site-collection"
        value={value}
      />,
    )
    await waitFor(() => {
      expect(capturedSortableSelectProps).not.toBeNull()
    })
    const isOptionDisabled = capturedSortableSelectProps.isOptionDisabled!
    expect(isOptionDisabled).toBeDefined()
    const expected = [false, false, ...Array(websites.length - 2).fill(true)]
    expect(websiteOptions.map(isOptionDisabled)).toEqual(expected)
  })

  it("renders course number, term and year under the option title in the dropdown menu (no brackets)", () => {
    const [option] = websiteHooks.formatWebsiteOptions(
      [
        makeWebsiteDetail({
          title: "Introduction to Linguistics",
          course_number: "24.900",
          term: "Fall",
          year: "2005",
        }),
      ],
      "url_path",
    )
    const { getByText, container } = render(
      <>{renderCourseOptionLabel(option, { context: "menu" })}</>,
    )
    expect(getByText("Introduction to Linguistics")).toBeInTheDocument()
    expect(getByText("24.900 · Fall 2005")).toBeInTheDocument()
    // no bracketed suffix anywhere
    expect(container.textContent).not.toContain("(")
  })

  it("renders only the title once an option is selected (context 'value')", () => {
    const [option] = websiteHooks.formatWebsiteOptions(
      [
        makeWebsiteDetail({
          title: "Introduction to Linguistics",
          term: "Fall",
          year: "2005",
        }),
      ],
      "url_path",
    )
    const { container } = render(
      <>{renderCourseOptionLabel(option, { context: "value" })}</>,
    )
    expect(container.textContent).toBe("Introduction to Linguistics")
    expect(container.textContent).not.toContain("Fall 2005")
  })

  describe("chips for the courses already in the list", () => {
    const savedCourse = () =>
      makeWebsiteDetail({
        title: "System Safety",
        url_path: "courses/16-63j-system-safety-spring-2016",
        course_number: "16.63J",
        term: "Spring",
        year: "2016",
      })

    it("looks saved courses up by url_path and shows their details", async () => {
      const course = savedCourse()
      useWebsiteSelectOptions.mockReturnValue({
        options: websiteOptions, // the first page, which lacks this course
        loadOptions: jest.fn().mockResolvedValue({ options: [] }),
      })
      fetchWebsiteOptionsByUrlPath.mockResolvedValue(
        websiteHooks.formatWebsiteOptions([course], "url_path"),
      )

      helper.render(
        <WebsiteCollectionField
          onChange={onChange}
          name="test-site-collection"
          value={[{ id: course.url_path as string, title: course.title }]}
        />,
      )

      expect(fetchWebsiteOptionsByUrlPath).toHaveBeenCalledWith([
        course.url_path,
      ])
      await waitFor(() => {
        expect(capturedSortableSelectProps.value).toEqual([
          {
            id: course.url_path,
            title: "System Safety",
            subtitle: "16.63J · Spring 2016",
          },
        ])
      })
    })

    it("doesn't look up saved courses that are among the loaded options", async () => {
      const course = savedCourse()
      useWebsiteSelectOptions.mockReturnValue({
        options: websiteHooks.formatWebsiteOptions([course], "url_path"),
        loadOptions: jest.fn().mockResolvedValue({ options: [] }),
      })

      helper.render(
        <WebsiteCollectionField
          onChange={onChange}
          name="test-site-collection"
          value={[{ id: course.url_path as string, title: course.title }]}
        />,
      )

      await waitFor(() => {
        expect(capturedSortableSelectProps.value[0].subtitle).toBe(
          "16.63J · Spring 2016",
        )
      })
      expect(fetchWebsiteOptionsByUrlPath).not.toHaveBeenCalled()
    })

    it("leaves the chips as plain titles when the lookup fails", async () => {
      const course = savedCourse()
      useWebsiteSelectOptions.mockReturnValue({
        options: [],
        loadOptions: jest.fn().mockResolvedValue({ options: [] }),
      })
      fetchWebsiteOptionsByUrlPath.mockRejectedValue(new Error("lookup failed"))

      helper.render(
        <WebsiteCollectionField
          onChange={onChange}
          name="test-site-collection"
          value={[{ id: course.url_path as string, title: course.title }]}
        />,
      )

      await waitFor(() => {
        expect(fetchWebsiteOptionsByUrlPath).toHaveBeenCalled()
      })
      expect(capturedSortableSelectProps.value).toEqual([
        { id: course.url_path, title: "System Safety", subtitle: "" },
      ])
    })

    it("saves only the id and title, not the details", async () => {
      const course = savedCourse()
      useWebsiteSelectOptions.mockReturnValue({
        options: [],
        loadOptions: jest.fn().mockResolvedValue({ options: [] }),
      })
      fetchWebsiteOptionsByUrlPath.mockResolvedValue(
        websiteHooks.formatWebsiteOptions([course], "url_path"),
      )

      helper.render(
        <WebsiteCollectionField
          onChange={onChange}
          name="test-site-collection"
          value={[{ id: course.url_path as string, title: course.title }]}
        />,
      )
      await waitFor(() => {
        expect(capturedSortableSelectProps.value[0].subtitle).toBeTruthy()
      })

      capturedSortableSelectProps.onChange([course.url_path])
      expect(onChange).toHaveBeenCalledWith({
        target: {
          name: "test-site-collection",
          value: [{ id: course.url_path, title: "System Safety" }],
        },
      })
    })
  })

  it("gives SortableSelect a getOptionLabel that includes the course details, for screen readers", async () => {
    const [option] = websiteHooks.formatWebsiteOptions(
      [
        makeWebsiteDetail({
          title: "System Safety",
          course_number: "16.63J",
          term: "Spring",
          year: "2016",
        }),
      ],
      "url_path",
    )
    useWebsiteSelectOptions.mockReturnValue({
      options: [option],
      loadOptions: jest.fn().mockResolvedValue({ options: [] }),
    })
    helper.render(
      <WebsiteCollectionField
        onChange={onChange}
        name="test-site-collection"
        value={[]}
      />,
    )
    await waitFor(() => {
      expect(capturedSortableSelectProps).not.toBeNull()
    })
    expect(capturedSortableSelectProps.getOptionLabel(option)).toBe(
      "System Safety, 16.63J, Spring 2016",
    )
  })

  it("courseOptionText is the title alone when a course has no details", () => {
    expect(courseOptionText({ label: "System Safety", value: "x" })).toBe(
      "System Safety",
    )
  })

  it("courseDetailsText joins course number and term/year, skipping what's missing", () => {
    expect(courseDetailsText("16.63J", "Spring", "2016")).toBe(
      "16.63J · Spring 2016",
    )
    expect(courseDetailsText(null, "Spring", "2016")).toBe("Spring 2016")
    expect(courseDetailsText("16.63J")).toBe("16.63J")
    expect(courseDetailsText("16.63J", null, "2016")).toBe("16.63J · 2016")
    expect(courseDetailsText()).toBe("")
  })
})
