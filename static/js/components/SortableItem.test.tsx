import React from "react"
import { render, screen } from "@testing-library/react"
import userEvent from "@testing-library/user-event"

import SortableItem from "./SortableItem"

jest.mock("@dnd-kit/sortable", () => ({
  useSortable: () => ({
    attributes: {},
    listeners: {},
    setNodeRef: jest.fn(),
    transform: null,
    transition: null,
  }),
}))

describe("SortableItem", () => {
  let deleteStub: jest.Mock<any, any>

  const renderItem = (props: { subtitle?: string } = {}) =>
    render(
      <SortableItem
        deleteItem={deleteStub}
        item="item-id"
        id="item-id"
        title="A TITLE"
        {...props}
      />,
    )

  beforeEach(() => {
    deleteStub = jest.fn()
  })

  it("should display the title and a drag handle", () => {
    renderItem()
    expect(screen.getByText("drag_indicator")).toBeInTheDocument()
    expect(screen.getByText("A TITLE")).toBeInTheDocument()
  })

  it("should display a subtitle next to the title when given one", () => {
    renderItem({ subtitle: "16.63J · Spring 2016" })
    expect(screen.getByText("A TITLE")).toBeInTheDocument()
    expect(screen.getByText("16.63J · Spring 2016")).toBeInTheDocument()
  })

  it("should separate the subtitle from the title for screen readers", () => {
    const { container } = renderItem({ subtitle: "16.63J · Spring 2016" })
    // the item's accessible name is built from this text, so without the
    // visually hidden comma it would run together as "A TITLE16.63J"
    expect(container.querySelector(".title")?.textContent).toBe(
      "A TITLE, 16.63J · Spring 2016",
    )
    expect(screen.getByText(",", { exact: false })).toHaveClass("sr-only")
  })

  it("should include a delete button", async () => {
    const user = userEvent.setup()
    renderItem()
    const deleteButton = screen.getByText("remove_circle_outline")
    expect(deleteButton).toBeInTheDocument()
    await user.click(deleteButton)
    expect(deleteStub).toHaveBeenCalledWith("item-id")
  })
})
