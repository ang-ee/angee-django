import { useState } from "react";
import type { Meta, StoryObj } from "@storybook/react-vite";
import { RemoteImagesBlockedNotice } from "@angee/ui";

const meta = {
  title: "Fragments/RemoteImagesBlockedNotice",
  component: RemoteImagesBlockedNotice,
  parameters: { layout: "padded" },
} satisfies Meta<typeof RemoteImagesBlockedNotice>;

export default meta;

type Story = StoryObj<typeof meta>;

export const Default: Story = {
  args: {
    loaded: false,
    onLoad: () => undefined,
  },
  render: function RemoteImagesNoticeStory(args) {
    const [loaded, setLoaded] = useState(args.loaded);
    return (
      <RemoteImagesBlockedNotice
        {...args}
        loaded={loaded}
        onLoad={() => setLoaded(true)}
        className="max-w-xl rounded-6 border border-border-subtle bg-inset"
      />
    );
  },
};
