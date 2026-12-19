package com.nodaysidle.kurek;

import android.content.Context;
import android.view.LayoutInflater;
import android.view.View;
import android.view.ViewGroup;
import android.widget.ImageView;
import android.widget.LinearLayout;
import android.widget.TextView;
import androidx.annotation.NonNull;
import androidx.recyclerview.widget.RecyclerView;
import java.util.List;

public class ChatAdapter extends RecyclerView.Adapter<RecyclerView.ViewHolder> {
    // The PC prefixes tool descriptions with a pictograph; the app shows its own vector icon instead.
    // Symbols (So, Sk), format and combining marks (variation selector, joiner) and spaces, by category.
    private static final String LEADING_PICTOGRAPHS = "^[\\p{So}\\p{Sk}\\p{Cf}\\p{M}\\s]+";

    static String stripLeadingPictographs(String description) {
        return description == null ? "" : description.replaceFirst(LEADING_PICTOGRAPHS, "");
    }

    private final List<ChatMessage> messages;

    public ChatAdapter(List<ChatMessage> messages) {
        this.messages = messages;
        setHasStableIds(true);
    }

    @Override
    public long getItemId(int position) {
        return messages.get(position).getId();
    }

    @Override
    public int getItemViewType(int position) {
        return messages.get(position).getType();
    }

    @NonNull
    @Override
    public RecyclerView.ViewHolder onCreateViewHolder(@NonNull ViewGroup parent, int viewType) {
        LayoutInflater inflater = LayoutInflater.from(parent.getContext());
        if (viewType == ChatMessage.TYPE_USER) {
            View view = inflater.inflate(R.layout.item_message_user, parent, false);
            return new UserViewHolder(view);
        } else {
            View view = inflater.inflate(R.layout.item_message_kurek, parent, false);
            return new KurekViewHolder(view);
        }
    }

    @Override
    public void onBindViewHolder(@NonNull RecyclerView.ViewHolder holder, int position) {
        ChatMessage msg = messages.get(position);
        if (holder instanceof UserViewHolder) {
            ((UserViewHolder) holder).bind(msg);
        } else if (holder instanceof KurekViewHolder) {
            ((KurekViewHolder) holder).bind(msg);
        }
    }

    @Override
    public int getItemCount() {
        return messages.size();
    }

    static class UserViewHolder extends RecyclerView.ViewHolder {
        final TextView txtMessage;
        final TextView txtTime;

        UserViewHolder(@NonNull View itemView) {
            super(itemView);
            txtMessage = itemView.findViewById(R.id.txtUserMessage);
            txtTime = itemView.findViewById(R.id.txtUserTime);
        }

        void bind(ChatMessage msg) {
            txtMessage.setText(msg.getText());
            txtTime.setText(msg.getTimestamp());
        }
    }

    static class KurekViewHolder extends RecyclerView.ViewHolder {
        final TextView txtMessage;
        final TextView txtTime;
        final LinearLayout layoutTools;
        final LinearLayout bubble;
        final ImageView iconError;

        private long boundMessageId = RecyclerView.NO_ID;
        private int boundToolCount = 0;

        KurekViewHolder(@NonNull View itemView) {
            super(itemView);
            txtMessage = itemView.findViewById(R.id.txtKurekMessage);
            txtTime = itemView.findViewById(R.id.txtKurekTime);
            layoutTools = itemView.findViewById(R.id.layoutToolCalls);
            bubble = itemView.findViewById(R.id.bubbleKurek);
            iconError = itemView.findViewById(R.id.iconKurekError);
        }

        // "name(args)": the name on line 1, the arguments (without the parentheses) on line 2.
        private static void bindTool(View pill, String text) {
            TextView name = pill.findViewById(R.id.txtToolName);
            TextView args = pill.findViewById(R.id.txtToolDesc);
            int open = text.indexOf('(');
            if (open <= 0) {
                name.setText(text);
                args.setVisibility(View.GONE);
                return;
            }
            int close = text.lastIndexOf(')');
            String inner = (close > open ? text.substring(open + 1, close) : text.substring(open + 1)).trim();
            name.setText(text.substring(0, open).trim());
            args.setText(inner);
            args.setVisibility(inner.isEmpty() ? View.GONE : View.VISIBLE);
        }

        void bind(ChatMessage msg) {
            Context ctx = itemView.getContext();
            txtMessage.setText(msg.getText());
            txtTime.setText(msg.getTimestamp());

            // Errors carry an icon and an errorContainer bubble; pending text uses onSurfaceVariant.
            boolean isError = !msg.isPending() && msg.getText() != null && msg.getText().startsWith("Error: ");
            bubble.setBackgroundResource(isError ? R.drawable.bg_error_message : R.drawable.bg_kurek_message);
            iconError.setVisibility(isError ? View.VISIBLE : View.GONE);
            int textColorRes = isError
                    ? R.color.on_error_container
                    : (msg.isPending() ? R.color.on_surface_variant : R.color.on_surface);
            txtMessage.setTextColor(ctx.getColor(textColorRes));

            bindToolsIncremental(ctx, msg);
        }

        private void bindToolsIncremental(Context ctx, ChatMessage msg) {
            List<String> tools = msg.getToolCalls();
            int newCount = tools.size();
            long msgId = msg.getId();

            if (newCount == 0) {
                if (boundToolCount != 0 || layoutTools.getChildCount() > 0) {
                    layoutTools.removeAllViews();
                }
                layoutTools.setVisibility(View.GONE);
                boundMessageId = msgId;
                boundToolCount = 0;
                return;
            }

            layoutTools.setVisibility(View.VISIBLE);
            if (boundMessageId == msgId && newCount == boundToolCount) {
                // Fast path: streaming sentence update on same message with unchanged tool calls.
                return;
            }

            LayoutInflater inflater = LayoutInflater.from(ctx);
            if (boundMessageId == msgId && newCount > boundToolCount) {
                // Incremental path: append only the newly added tool call pills.
                for (int i = boundToolCount; i < newCount; i++) {
                    View pill = inflater.inflate(R.layout.item_tool_pill, layoutTools, false);
                    bindTool(pill, stripLeadingPictographs(tools.get(i)));
                    layoutTools.addView(pill);
                }
            } else {
                // Recycled holder bound to a different message: reuse existing pill views where possible.
                int existing = layoutTools.getChildCount();
                if (existing > newCount) {
                    layoutTools.removeViews(newCount, existing - newCount);
                }
                for (int i = 0; i < newCount; i++) {
                    View pill;
                    if (i < layoutTools.getChildCount()) {
                        pill = layoutTools.getChildAt(i);
                    } else {
                        pill = inflater.inflate(R.layout.item_tool_pill, layoutTools, false);
                        layoutTools.addView(pill);
                    }
                    bindTool(pill, stripLeadingPictographs(tools.get(i)));
                }
            }
            boundMessageId = msgId;
            boundToolCount = newCount;
        }
    }
}
