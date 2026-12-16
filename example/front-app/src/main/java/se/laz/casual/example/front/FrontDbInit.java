/*
 * Copyright (c) 2026, The casual project. All rights reserved.
 *
 * This software is licensed under the MIT license, https://opensource.org/licenses/MIT
 */
package se.laz.casual.example.front;

import io.quarkus.runtime.StartupEvent;
import jakarta.enterprise.context.ApplicationScoped;
import jakarta.enterprise.event.Observes;
import jakarta.inject.Inject;

import javax.sql.DataSource;
import java.sql.Connection;
import java.sql.PreparedStatement;
import java.sql.SQLException;
import java.sql.Statement;
import java.util.logging.Logger;

/**
 * Initializes the local H2 table used to enlist a second XA resource in front-app transactions.
 */
@ApplicationScoped
public class FrontDbInit
{
    static final int SHARD_COUNT = 2048;
    private static final Logger LOG = Logger.getLogger(FrontDbInit.class.getName());

    private final DataSource dataSource;

    @Inject
    public FrontDbInit(DataSource dataSource)
    {
        this.dataSource = dataSource;
    }

    void onStart(@Observes StartupEvent ev)
    {
        try (Connection conn = dataSource.getConnection();
             Statement stmt = conn.createStatement())
        {
            stmt.execute("CREATE TABLE IF NOT EXISTS front_counter (id INT PRIMARY KEY, \"VALUE\" BIGINT NOT NULL)");
            try (PreparedStatement merge = conn.prepareStatement("MERGE INTO front_counter KEY(id) VALUES (?, 0)"))
            {
                for (int id = 1; id <= SHARD_COUNT; id++)
                {
                    merge.setInt(1, id);
                    merge.addBatch();
                }
                merge.executeBatch();
            }
            LOG.info("Front counter table initialized");
        }
        catch (SQLException e)
        {
            throw new IllegalStateException("Failed to initialize front counter table", e);
        }
    }
}
