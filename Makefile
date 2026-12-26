CC      = gcc
CFLAGS  = -std=gnu11 -Wall -Wextra -pthread
LDLIBS  = -pthread

SERVER       = server
CLIENT       = client
SERVER_OBJS  = server.o session.o room.o exam.o proto.o
CLIENT_OBJS  = client.o proto.o

all: $(SERVER) $(CLIENT)

$(SERVER): $(SERVER_OBJS)
	$(CC) $(CFLAGS) -o $(SERVER) $(SERVER_OBJS) $(LDLIBS)

$(CLIENT): $(CLIENT_OBJS)
	$(CC) $(CFLAGS) -o $(CLIENT) $(CLIENT_OBJS) $(LDLIBS)

server.o: server.c proto.h session.h room.h exam.h
	$(CC) $(CFLAGS) -c server.c

session.o: session.c session.h proto.h
	$(CC) $(CFLAGS) -c session.c

room.o: room.c room.h session.h exam.h proto.h
	$(CC) $(CFLAGS) -c room.c

exam.o: exam.c exam.h proto.h
	$(CC) $(CFLAGS) -c exam.c

proto.o: proto.c proto.h
	$(CC) $(CFLAGS) -c proto.c

client.o: client.c proto.h
	$(CC) $(CFLAGS) -c client.c

clean:
	rm -f $(SERVER) $(CLIENT) $(SERVER_OBJS) client.o

.PHONY: all clean
