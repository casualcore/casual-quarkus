/*
 * Copyright (c) 2026, The casual project. All rights reserved.
 *
 * This software is licensed under the MIT license, https://opensource.org/licenses/MIT
 */
package se.laz.casual.example.front;

import jakarta.inject.Inject;
import jakarta.transaction.Transactional;
import jakarta.ws.rs.GET;
import jakarta.ws.rs.Path;
import jakarta.ws.rs.Produces;
import jakarta.ws.rs.core.MediaType;

import javax.sql.DataSource;
import java.sql.Connection;
import java.sql.ResultSet;
import java.sql.SQLException;
import java.sql.Statement;

/**
 * Exposes the committed local counter value for end-to-end 2PC accounting verification.
 */
@Path("/counter")
public class FrontCounterResource
{
    private final DataSource dataSource;

    @Inject
    public FrontCounterResource(DataSource dataSource)
    {
        this.dataSource = dataSource;
    }

    @GET
    @Produces(MediaType.TEXT_PLAIN)
    @Transactional(Transactional.TxType.NOT_SUPPORTED)
    public long getCounter()
    {
        try (Connection conn = dataSource.getConnection();
             Statement stmt = conn.createStatement();
             ResultSet rs = stmt.executeQuery("SELECT COALESCE(SUM(\"VALUE\"), 0) FROM front_counter"))
        {
            rs.next();
            return rs.getLong(1);
        }
        catch (SQLException e)
        {
            throw new IllegalStateException("Failed to read front counter", e);
        }
    }
}
