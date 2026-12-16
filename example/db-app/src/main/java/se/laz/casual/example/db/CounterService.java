/*
 * Copyright (c) 2026, The casual project. All rights reserved.
 *
 * This software is licensed under the MIT license, https://opensource.org/licenses/MIT
 */
package se.laz.casual.example.db;

import jakarta.enterprise.context.ApplicationScoped;
import jakarta.inject.Inject;
import jakarta.transaction.Transactional;
import se.laz.casual.api.buffer.type.OctetBuffer;
import se.laz.casual.api.service.CasualService;
import se.laz.casual.jca.inbound.handler.InboundRequest;
import se.laz.casual.jca.inbound.handler.InboundResponse;

import javax.sql.DataSource;
import java.nio.charset.StandardCharsets;
import java.sql.Connection;
import java.sql.PreparedStatement;
import java.sql.ResultSet;
import java.sql.SQLException;
import java.util.concurrent.atomic.AtomicInteger;

@ApplicationScoped
public class CounterService
{
    private final DataSource dataSource;
    private final AtomicInteger shardSequence = new AtomicInteger();

    @Inject
    public CounterService(DataSource dataSource)
    {
        this.dataSource = dataSource;
    }

    @CasualService(name = "db_counter", category = "db")
    @Transactional(Transactional.TxType.REQUIRED)
    public InboundResponse incrementCounter(InboundRequest request)
    {
        int shardId = Math.floorMod(shardSequence.getAndIncrement(), DbInit.SHARD_COUNT) + 1;
        try (Connection conn = dataSource.getConnection();
             PreparedStatement update = conn.prepareStatement(
                     "UPDATE counter SET \"VALUE\" = \"VALUE\" + 1 WHERE id = ?");
             PreparedStatement select = conn.prepareStatement(
                     "SELECT \"VALUE\" FROM counter WHERE id = ?"))
        {
            update.setInt(1, shardId);
            update.executeUpdate();

            select.setInt(1, shardId);
            long newValue;
            try (ResultSet rs = select.executeQuery())
            {
                rs.next();
                newValue = rs.getLong(1);
            }

            return InboundResponse.createBuilder()
                    .buffer(OctetBuffer.of(String.valueOf(newValue).getBytes(StandardCharsets.UTF_8)))
                    .build();
        }
        catch (SQLException e)
        {
            throw new IllegalStateException("Counter update failed", e);
        }
    }
}
